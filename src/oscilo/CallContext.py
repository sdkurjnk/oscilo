from __future__ import annotations

import dis
from dataclasses import dataclass


# 제너레이터/코루틴이 멈추는 지점의 opcode. 3.8~3.10은 yield from과 await가
# YIELD_FROM에서 멈추고, 3.11+는 YIELD_FROM이 사라져 opmap에 없다(YIELD_VALUE만 남음).
_SUSPEND_OPCODES = frozenset(
    dis.opmap[name]
    for name in ("YIELD_VALUE", "YIELD_FROM")
    if name in dis.opmap
)


def is_suspended_return(frame):
    if frame is None:
        return False

    instruction_offset = getattr(frame, "f_lasti", -1)
    code = getattr(frame, "f_code", None)
    bytecode = getattr(code, "co_code", b"")

    # f_lasti 위치는 버전마다 다르다. 3.8~3.12는 suspend opcode 자리(offset),
    # 3.13은 그다음 RESUME(offset-2), 3.8~3.10의 YIELD_FROM은 resume 시 재실행하려고
    # f_lasti를 한 명령어 되감아 opcode 앞(offset+2)을 가리킨다.
    candidate_offsets = (
        instruction_offset,
        instruction_offset - 2,
        instruction_offset + 2,
    )

    return any(
        0 <= offset < len(bytecode)
        and bytecode[offset] in _SUSPEND_OPCODES
        for offset in candidate_offsets
    )


@dataclass(frozen=True)
class CallContext:
    # 이벤트가 일어난 호출 하나를 나타낸다. 만든 뒤에는 바꾸지 않는다.
    call_id: int
    parent_call_id: int | None
    call_depth: int


class CallContextManager:
    def __init__(self):
        self._next_call_id = 1
        self._contexts = {}
        self._cleanup_traces = {}

    def next_id(self):
        # ID 공간을 공유해서, 합성된 identity(예: closure cell에 대한 ENCLOSING
        # var_id)가 frame 기반 call_id 값과 절대 충돌하지 않도록 한다.
        new_id = self._next_call_id
        self._next_call_id += 1
        return new_id

    def ensure_context(self, frame):
        if frame is None:
            return None

        existing_context = self._contexts.get(frame)
        if existing_context is not None:
            return existing_context

        missing_frames = []
        current_frame = frame

        # 이미 알려진 logging ancestor를 향해 거슬러 올라간다. 그 ancestor와
        # 요청된 frame 사이에 있는 frame들도 context를 가져야 parent 연결과
        # call depth가 끊기지 않고 이어진다.
        while (
            current_frame is not None
            and current_frame not in self._contexts
        ):
            missing_frames.append(current_frame)
            current_frame = current_frame.f_back

        if current_frame is None:
            # logging ancestor가 존재하지 않는다. context 트리에 무관한 인터프리터나
            # 테스트 러너 frame을 끌어들이는 대신, 요청된 frame이 새로운 logging
            # chain의 root가 된다.
            return self._create_context(
                frame,
                parent_context=None,
            )

        parent_context = self._contexts[current_frame]

        for missing_frame in reversed(missing_frames):
            context = self._create_context(
                missing_frame,
                parent_context,
            )

            # 요청된 frame은 관련(relevant) frame이므로 그 정상 return tracer가
            # on_return()을 호출한다. 자동으로 생성된 gap frame만 가벼운
            # return 전용 cleanup tracer가 필요하다.
            if missing_frame is not frame:
                self._attach_return_cleanup(missing_frame)

            parent_context = context

        return self._contexts[frame]

    def on_return(self, frame):
        # frame이 진짜로 끝났을 때만 부른다. yield로 멈춘 것인지는 호출하는
        # tracer가 is_suspended_return()으로 먼저 가려낸다.
        if frame is None:
            return

        self._contexts.pop(frame, None)
        self._restore_cleanup_trace(frame)

    def clear(self):
        for frame in list(self._cleanup_traces):
            self._restore_cleanup_trace(frame)

        self._contexts.clear()
        self._next_call_id = 1

    def _create_context(self, frame, parent_context):
        parent_call_id = None
        call_depth = 1

        if parent_context is not None:
            parent_call_id = parent_context.call_id
            call_depth = parent_context.call_depth + 1

        context = CallContext(
            call_id=self.next_id(),
            parent_call_id=parent_call_id,
            call_depth=call_depth,
        )

        self._contexts[frame] = context

        return context

    def _attach_return_cleanup(self, frame):
        if frame in self._cleanup_traces:
            return

        # 이미 local tracer가 있는 frame은 relevant한 frame으로 간주된다. 그
        # 정상 return 경로가 on_return()을 호출해야 하므로 그 tracer를 대체하지 않는다.
        if getattr(frame, "f_trace", None) is not None:
            return

        previous_trace_lines = getattr(
            frame,
            "f_trace_lines",
            True,
        )

        def cleanup_trace(current_frame, event, arg):
            if event == "return":
                if is_suspended_return(current_frame):
                    return cleanup_trace

                self.on_return(current_frame)
                return None

            return cleanup_trace

        frame.f_trace = cleanup_trace
        frame.f_trace_lines = False

        self._cleanup_traces[frame] = {
            "installed_trace": cleanup_trace,
            "previous_trace_lines": previous_trace_lines,
        }

    def _restore_cleanup_trace(self, frame):
        cleanup_state = self._cleanup_traces.pop(
            frame,
            None,
        )

        if cleanup_state is None:
            return

        installed_trace = cleanup_state["installed_trace"]

        # 정리용 tracer는 f_trace가 비어 있던 frame에만 붙으므로 되돌릴 값은 None이다.
        # 그 사이 다른 tracer로 바뀌었다면 건드리지 않는다.
        if getattr(frame, "f_trace", None) is installed_trace:
            frame.f_trace = None

        frame.f_trace_lines = cleanup_state[
            "previous_trace_lines"
        ]