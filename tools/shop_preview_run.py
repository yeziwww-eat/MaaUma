"""已核商品的预览闭环：定位→配置数量→取消→核余额；永不付款。"""
import json
import time
from pathlib import Path
from uuid import uuid4
from dataclasses import asdict
from monthly_shop import merge_shop_settings
from shop_product_selection import CatalogSelection, ProductSelection, read_product_selection
from shop_quantity_selection import configure_selected_quantity
from shop_quantity_preview import read_quantity_preview, VERIFIED_PREVIEW_PRODUCTS
from shop_submit import ShopSubmitError
from nav_lib import TapResultUnknown
from task_click_chain import _write_journal

def run_shop_preview(nav, directory, *, shop, product, quantity, route_id,
                     route_verified, read_settings, guard, journal):
    """route_id标识本次入口链。日志不跨入口/商品/数量复用，默认配置零输入。"""
    if (type(quantity) is not int or quantity<0 or type(route_id) is not str
            or not route_id.strip() or route_verified is not True
            or not callable(guard) or not callable(read_settings)):
        raise ShopSubmitError('预览缺明确数量、本次入口或门禁')
    directory,journal=Path(directory),Path(journal)
    identity=dict(shop=shop,product=product,quantity=quantity,route_id=route_id)
    def ready():
        # 与商品定位、数量调整保持相同契约；0/空值对象不能被当作允许。
        permitted = guard()
        if permitted is not None and permitted is not True:
            raise ShopSubmitError('预览设备门禁拒绝')
    def selected():
        ready()
        cfg=merge_shop_settings({},read_settings())['monthly_shop']
        if shop not in cfg['shops']:raise ShopSubmitError('未知店铺')
        item=cfg['shops'][shop]
        return (quantity>0 and cfg['enabled'] and item['enabled']
                and product in item['items'] and item['quantities'].get(product,0)==quantity)
    try:state=json.loads(journal.read_text(encoding='utf8'))
    except FileNotFoundError:state=None
    if state is not None and (state.get('identity')!=identity
            or state.get('phase') not in ('new','opening','opened','quantity_ready','cancelling','completed')):
        raise ShopSubmitError('预览原日志身份或阶段不符')
    if state is not None and state['phase']=='completed':
        return {'status':'preview_completed','can_submit':False,'journal':str(journal)}
    if state is None and not selected():
        return {'status':'not_planned','can_submit':False}
    if (shop,product) not in VERIFIED_PREVIEW_PRODUCTS or not 1<=quantity<=9:
        raise ShopSubmitError('预览商品/数量布局未取证')
    directory.mkdir(parents=True,exist_ok=True);journal.parent.mkdir(parents=True,exist_ok=True)
    if state is None:state=dict(identity=identity,phase='new',actions=[],can_submit=False)
    def save():_write_journal(journal,state)
    save()
    def live_guard():
        ready()
        if not selected():raise ShopSubmitError('商品预览期间配置变化')
    if state['phase']=='new':
        live_guard()
        def record(selection):
            if quantity>selection['limit_value'] or quantity*selection['unit_price']>selection['balance']:
                raise ShopSubmitError('原行余额/限额不足以预览明确数量')
            state.update(phase='opening',selection=selection)
            state['actions'].append(dict(kind='open',frame=selection['frame']))
            save()
        CatalogSelection(nav,shop=shop,route_verified=True,guard=live_guard).open_preview(
            directory/('catalog-'+uuid4().hex+'.png'),product=product,record=record)
        state['phase']='opened';save()
    # opening表示入口可能已派发：只读当前弹窗，不重放入口。
    if 'selection' not in state:
        raise ShopSubmitError('原预览选择证据缺失')
    selection=ProductSelection(**state['selection'])
    if (selection.shop, selection.product) != (shop, product):
        raise ShopSubmitError('原商品行与本次预览请求不符')
    if state['phase'] in ('opening','opened'):
        live_guard()
        result=configure_selected_quantity(nav,directory,selection=selection,quantity=quantity,
            read_settings=read_settings,guard=live_guard,journal=journal.with_name(journal.name+'.quantity'))
        if result['status']!='quantity_ready':
            raise ShopSubmitError('原数量未核实')
        state.update(phase='quantity_ready',preview=asdict(result['preview']))
        state['actions'][0]['observed_after']=result['preview'].frame
        save()
    if state['phase']=='quantity_ready':
        # 取消是退出而非购买；即使用户关配置也允许结束已打开的预览。
        ready();started=time.monotonic()
        frame=directory/('cancel-'+uuid4().hex+'.png')
        if nav.shot(str(frame)) is not True:raise ShopSubmitError('取消前截图失败')
        preview=read_quantity_preview(frame,selection=selection,ocr_saved_frame=nav.ocr_saved_frame)
        if preview.frame != str(frame) or preview.quantity != quantity:
            raise ShopSubmitError('取消前帧或数量与本次预览不符')
        ready()
        if time.monotonic()-started>=30:raise ShopSubmitError('取消前预览证据已过期')
        state.update(phase='cancelling', preview=asdict(preview))
        state['actions'].append(dict(kind='cancel',frame=str(frame),target=preview.cancel_box))
        save()
        ready()
        if time.monotonic()-started>=30:raise ShopSubmitError('取消意图后帧已过期')
        try:
            nav.tap_box(preview.cancel_box,'取消商店预览（不付款）',wait=3)
        except TapResultUnknown as exc:
            # tap_box 恒返回 None，回执不明只以异常表达；可能已经派发，保留cancelling，
            # 下次只核原结果，不重点击。
            raise ShopSubmitError('取消输入结果未确认，保留原预览未决') from exc
    # cancelling中断后仅核列表，绝不再次点击取消或兑换。
    if state['phase']=='cancelling':
        ready();frame=directory/('returned-'+uuid4().hex+'.png')
        if nav.shot(str(frame)) is not True:raise ShopSubmitError('取消后截图失败')
        current=read_product_selection(frame,shop=shop,product=product,ocr_saved_frame=nav.ocr_saved_frame)
        if any(getattr(current,k)!=getattr(selection,k) for k in
               ('shop','product','unit_price','balance','limit_kind','limit_value')):
            raise ShopSubmitError('取消后商品或实际余额/限额发生变化')
        state['actions'][-1]['observed_after']=str(frame)
        state.update(phase='completed',after=asdict(current),payments=0)
        save()
    return {'status':'preview_completed','can_submit':False,'journal':str(journal)}
