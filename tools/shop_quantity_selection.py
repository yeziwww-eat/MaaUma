"""用户明确数量的原生预览设置；无付款/账本初始化能力，未决调整不重放。"""
import json
from dataclasses import asdict
from pathlib import Path
import time
from uuid import uuid4
from monthly_shop import merge_shop_settings
from shop_product_selection import ProductSelection
from shop_quantity_preview import QuantityPreview, read_quantity_preview, VERIFIED_PREVIEW_PRODUCTS
from shop_submit import ShopSubmitError
from task_click_chain import _write_journal

def configure_selected_quantity(nav, directory, *, selection, quantity,
                                read_settings, guard, journal):
    """仅已取证四叶草闹钟/金币1..9。调用方持本次店铺绑定、设备独占锁及加载监督。"""
    if (type(selection) is not ProductSelection or not callable(guard)
            or not callable(read_settings) or type(quantity) is not int or quantity < 0):
        raise ShopSubmitError('缺本次已核商品、门禁或明确数量')
    def configured():
        # 父任务门禁撤销时不能把False当成无异常成功，否则仍会调整用户数量。
        permitted=guard()
        if permitted is not None and permitted is not True:
            raise ShopSubmitError('数量调整设备门禁拒绝')
        config = merge_shop_settings({}, read_settings())['monthly_shop']
        shop = config['shops'][selection.shop]
        return (quantity > 0 and config['enabled'] and shop['enabled']
                and selection.product in shop['items']
                and shop['quantities'].get(selection.product,0) == quantity)
    if not configured():
        return {'status':'not_planned','can_submit':False}
    if ((selection.shop,selection.product) not in VERIFIED_PREVIEW_PRODUCTS
            or not 1 <= quantity <= 9 or quantity > selection.limit_value
            or quantity * selection.unit_price > selection.balance):
        raise ShopSubmitError('明确数量超出已核布局、余额或限额')
    journal, directory = Path(journal), Path(directory)
    identity = dict(selection=asdict(selection), quantity=quantity)
    # JSON往返统一tuple/list，不因重启从JSON读取而丢失原目标身份。
    identity = json.loads(json.dumps(identity))
    try:state = json.loads(journal.read_text(encoding='utf8'))
    except FileNotFoundError:state = dict(identity=identity,actions=[],completed=False)
    if state.get('identity') != identity:
        raise ShopSubmitError('数量日志不属于原商品/数量/入口来源')
    directory.mkdir(parents=True,exist_ok=True);journal.parent.mkdir(parents=True,exist_ok=True)
    def save():_write_journal(journal,state)
    save()
    for _ in range(10):
        if not configured():
            raise ShopSubmitError('数量调整期间用户配置变化，不继续')
        started=time.monotonic()
        frame=directory/('quantity-'+uuid4().hex+'.png')
        if nav.shot(str(frame)) is not True:
            raise ShopSubmitError('数量调整新帧失败')
        preview=read_quantity_preview(frame,selection=selection,ocr_saved_frame=nav.ocr_saved_frame)
        if type(preview) is not QuantityPreview or preview.can_submit is not False:
            raise ShopSubmitError('数量读回未核实')
        if time.monotonic()-started>=30:
            raise ShopSubmitError('数量新帧过期')
        pending=[a for a in state['actions'] if 'observed_after' not in a]
        if len(pending)>1:
            raise ShopSubmitError('多个数量调整未决')
        if pending:
            if preview.quantity!=pending[0]['expected_quantity'] or preview.frame==pending[0]['frame']:
                raise ShopSubmitError('原数量调整后继未核实，禁止重放')
            pending[0]['observed_after']=preview.frame
            save()
        if state['completed'] and preview.quantity!=quantity:
            raise ShopSubmitError('已完成的数量日志与当前弹窗冲突')
        if preview.quantity==quantity:
            state.update(completed=True,preview=asdict(preview));save()
            return {'status':'quantity_ready','preview':preview,'can_submit':False}
        if not configured() or time.monotonic()-started>=30:
            raise ShopSubmitError('派发前配置变化或数量新帧过期')
        delta=1 if preview.quantity<quantity else -1
        point=(544,675) if delta==1 else (176,675)
        state['actions'].append(dict(frame=preview.frame,quantity=preview.quantity,
            expected_quantity=preview.quantity+delta,point=point))
        save()  # 派发前保存意图；未知结果只认新帧后继，不再发同一个加/减号。
        if not configured() or time.monotonic()-started>=30:
            raise ShopSubmitError('数量意图落盘后配置变化或帧过期；保留未决')
        if nav.tap(*point,wait=3) is False:
            # False只说明未确认；可能已发到设备，原加减意图必须保留并仅核后继。
            raise ShopSubmitError('数量调整输入结果未确认，保留原意图')
    raise ShopSubmitError('数量调整阶段预算耗尽，保留原日志')
