"""目录交接专用本地OCR；仅处理保存帧或内存裁剪，无设备控制器。"""
from pathlib import Path


class SavedCatalogOCR:
    def __init__(self, resource_path):
        import numpy as np
        from PIL import Image
        from maa.controller import CustomController
        from maa.resource import Resource
        from maa.tasker import Tasker
        from maa.pipeline import JOCR, JRecognitionType

        class LocalController(CustomController):
            def connect(self):return True
            def request_uuid(self):return "legend-saved-catalog-ocr"

        self.np,self.Image,self.JOCR,self.kind=np,Image,JOCR,JRecognitionType.OCR
        self.controller=LocalController()
        if not self.controller.post_connection().wait().succeeded:
            raise OSError("本地目录OCR控制器初始化失败")
        self.resource=Resource()
        if not self.resource.post_bundle(Path(resource_path)).wait().succeeded:
            raise OSError("本地目录OCR资源加载失败")
        self.tasker=Tasker()
        self.tasker.bind(self.resource,self.controller)

    def recognize_image(self,image,*,only_rec):
        if type(only_rec) is not bool:
            raise ValueError("本地OCR识别模式须明确")
        array=self.np.asarray(image.convert("RGB"))[:,:,::-1].copy()
        job=self.tasker.post_recognition(self.kind,
            self.JOCR(roi=(0,0,0,0),only_rec=only_rec),array)
        job.wait()
        if not job.succeeded:raise OSError("本地目录OCR失败")
        detail=job.get()
        if not detail or not detail.nodes:
            raise OSError("本地目录OCR没有识别结果")
        raw=detail.nodes[0].recognition.raw_detail
        if not isinstance(raw,dict) or not isinstance(raw.get("all"),list):
            raise OSError("本地目录OCR结果格式无效")
        return raw["all"]

    def ocr_saved_frame(self,frame,roi,*,scale):
        if type(scale) is not int or not 1<=scale<=4:
            raise ValueError("本地目录OCR缩放非法")
        if len(roi)!=4 or any(type(v) is not int for v in roi):
            raise ValueError("本地目录OCR区域非法")
        x,y,w,h=roi
        with self.Image.open(frame) as image:
            if x<0 or y<0 or w<=0 or h<=0 or x+w>image.width or y+h>image.height:
                raise ValueError("本地目录OCR区域越界")
            crop=image.convert("RGB").crop((x,y,x+w,y+h)).resize(
                (w*scale,h*scale),self.Image.Resampling.LANCZOS)
        blocks=self.recognize_image(crop,only_rec=False)
        result=[]
        for block in blocks:
            bx,by,bw,bh=block["box"]
            result.append(dict(text=block["text"],score=block["score"],
                box=[x+bx/scale,y+by/scale,bw/scale,bh/scale]))
        return result
