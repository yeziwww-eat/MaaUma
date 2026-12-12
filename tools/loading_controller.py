"""MaaFramework controller callbacks that wait before sending new input."""

import logging
from collections.abc import Callable

import numpy
from maa.controller import Controller, CustomController
from maa.job import Job


_logger = logging.getLogger(__name__)


class _LoadingController(CustomController):
    def __init__(self, raw_controller: Controller, wait_ready: Callable[[], None]):
        self._raw = raw_controller
        self._wait_ready = wait_ready
        self._active_contacts: set[int] = set()
        self._active_keys: set[int] = set()
        super().__init__()
        # The returned frame already uses the raw controller's input coordinates.
        if not self.set_screenshot_use_raw_size(True):
            raise RuntimeError("Failed to preserve the controller screenshot size.")

    def connect(self) -> bool:
        return self.connected()

    def connected(self) -> bool:
        return self._raw.connected

    def request_uuid(self) -> str:
        return self._raw.uuid

    def screencap(self) -> numpy.ndarray:
        if not self._raw.post_screencap().wait().succeeded:
            raise RuntimeError("Raw controller screenshot failed.")
        return self._raw.cached_image

    def _run_action(
        self, post: Callable[..., Job], *args: object, check_ready: bool = True
    ) -> bool:
        try:
            if check_ready:
                self._wait_ready()
            return bool(post(*args).wait().succeeded)
        except BaseException:
            # ctypes cannot propagate Python exceptions to the native job.
            _logger.exception("Controller action %s failed", post.__name__)
            return False

    def click(self, x: int, y: int) -> bool:
        return self._run_action(self._raw.post_click, x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        return self._run_action(self._raw.post_swipe, x1, y1, x2, y2, duration)

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        succeeded = self._run_action(self._raw.post_touch_down, x, y, contact, pressure)
        if succeeded:
            self._active_contacts.add(contact)
        return succeeded

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return self._run_action(
            self._raw.post_touch_move, x, y, contact, pressure,
            check_ready=contact not in self._active_contacts,
        )

    def touch_up(self, contact: int) -> bool:
        succeeded = self._run_action(
            self._raw.post_touch_up, contact,
            check_ready=contact not in self._active_contacts,
        )
        if succeeded:
            self._active_contacts.discard(contact)
        return succeeded

    def click_key(self, keycode: int) -> bool:
        return self._run_action(self._raw.post_click_key, keycode)

    def key_down(self, keycode: int) -> bool:
        succeeded = self._run_action(self._raw.post_key_down, keycode)
        if succeeded:
            self._active_keys.add(keycode)
        return succeeded

    def key_up(self, keycode: int) -> bool:
        succeeded = self._run_action(
            self._raw.post_key_up, keycode,
            check_ready=keycode not in self._active_keys,
        )
        if succeeded:
            self._active_keys.discard(keycode)
        return succeeded

    def input_text(self, text: str) -> bool:
        return self._run_action(self._raw.post_input_text, text)

    def start_app(self, intent: str) -> bool:
        return self._run_action(self._raw.post_start_app, intent)

    def stop_app(self, intent: str) -> bool:
        return self._run_action(self._raw.post_stop_app, intent)

    def scroll(self, dx: int, dy: int) -> bool:
        return self._run_action(self._raw.post_scroll, dx, dy)

    def relative_move(self, dx: int, dy: int) -> bool:
        return self._run_action(self._raw.post_relative_move, dx, dy)

    def shell(self, cmd: str, timeout: int) -> str | None:
        try:
            self._wait_ready()
            if self._raw.post_shell(cmd, timeout).wait().succeeded:
                return self._raw.shell_output
        except BaseException:
            _logger.exception("Controller shell action failed")
        return None

    def inactive(self) -> bool:
        return self._run_action(self._raw.post_inactive, check_ready=False)


def make_loading_controller(
    raw_controller: Controller, wait_ready: Callable[[], None]
) -> CustomController:
    """Wrap a connected controller. Keep the returned instance alive while bound.

    The readiness callback must use the raw controller for screenshots and raise
    if it cannot establish readiness. The caller posts the custom connection
    before binding it to the tasker.
    """
    return _LoadingController(raw_controller, wait_ready)
