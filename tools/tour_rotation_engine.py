"""正式父 Engine 的巡演目录取证通道。设备控制器与锁由父 Engine 持有。"""

from PIL import Image

if __package__:
    from .legend_saved_ocr import SavedCatalogOCR
    from .story_dialogs import identify_dialog
    from .task_loading_monitor import GameConnectionPending
    from .tour_catalog_page import CATALOG_SCROLL_MS
    from . import nav_lib
else:
    from legend_saved_ocr import SavedCatalogOCR
    from story_dialogs import identify_dialog
    from task_loading_monitor import GameConnectionPending
    from tour_catalog_page import CATALOG_SCROLL_MS
    import nav_lib


class TourRotationEngineNav:
    def __init__(self, engine, asset, *, dispatch_lock, stop_lock):
        self.lock, self.controller = engine.lock, engine.ctrl
        self.dispatch_lock = dispatch_lock
        self.stop_lock = stop_lock
        self.stop_flag = engine.stop_flag
        self.reader = SavedCatalogOCR(asset)

    spend_guard = staticmethod(nav_lib.spend_guard)
    gem_screen = staticmethod(nav_lib.gem_screen)
    resolve_home_component = staticmethod(nav_lib.resolve_home_component)
    foreground_state_for_home = staticmethod(nav_lib.foreground_state_for_home)

    def shot(self, frame):
        with self.lock:
            if not self.controller.post_screencap().wait().succeeded:
                return False
            image = self.controller.cached_image.copy()
        if image.shape != (1280, 720, 3):
            return False
        Image.fromarray(image[:, :, ::-1]).save(frame)
        if identify_dialog(frame) == "connection_error":
            raise GameConnectionPending("巡演取证检测到连线错误，保留原归档")
        return True

    def ocr_saved_frame(self, frame, roi, *, scale):
        with self.lock:
            return self.reader.ocr_saved_frame(frame, roi, scale=scale)

    def tap_box_checked(self, box, why, *, wait, before_input):
        with self.lock:
            x, y = nav_lib.center(box)
            with self.dispatch_lock, self.stop_lock:
                if before_input() is not True:
                    return False
                job = self.controller.post_click(round(x), round(y))
            success = job.wait().succeeded
        return success is True and not self.stop_flag.wait(wait)

    def swipe_checked(self, gesture, *, before_input):
        with self.lock:
            with self.dispatch_lock, self.stop_lock:
                if before_input() is not True:
                    return False
                job = self.controller.post_swipe(*gesture, CATALOG_SCROLL_MS)
            success = job.wait().succeeded
        return success is True and not self.stop_flag.wait(0.9)
