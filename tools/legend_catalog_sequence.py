def assemble_legend_observed_rows(pages, links):
    if len(links) != len(pages)-1:
        raise ValueError('传奇相邻帧观察数不完整')
    offsets = [0]
    proof = []
    for index, link in enumerate(links):
        if (link['first_frame'] != pages[index]['frame']
                or link['second_frame'] != pages[index+1]['frame']):
            raise ValueError('传奇重叠证明与帧序列不一致')
        matches = [c for c in link['candidates'] if c['worst_mae'] <= 10]
        shifts = {c['first_row']-c['second_row'] for c in matches}
        if len(shifts) != 1:
            raise ValueError(f'传奇第{index}组重叠行偏移缺失或冲突：{shifts}')
        shift = shifts.pop()
        if shift < 0:
            raise ValueError('传奇只读升序向下采集中出现反向行偏移')
        offsets.append(offsets[-1]+shift)
        proof.append({'first_frame':link['first_frame'],'second_frame':link['second_frame'],
                      'row_shift':shift,'matches':matches})
    rows = {}
    for page, offset in zip(pages, offsets):
        for card in page['layout']['cards']:
            row = offset+card['row']
            cell = rows.setdefault(row,{}).setdefault(card['column'],[])
            cell.append({'frame':page['frame'],'box':card['box']})
    if sorted(rows) != list(range(max(rows)+1)):
        raise ValueError('传奇观察全局行号不连续')
    for row, cells in rows.items():
        expected = [0,1] if row==max(rows) else [0,1,2]
        if sorted(cells)!=expected:
            raise ValueError(f'传奇第{row}行完整列未核实')
    if pages[-1]['layout']['bottom_empty_slot'] is None:
        raise ValueError('传奇末行第三空格没有同帧布局证据')
    return {'status':'observed_row_sequence','rows':rows,'offsets':offsets,'overlap_proof':proof,
            'observed_cards':sum(len(cells) for cells in rows.values()),
            'stable_targets_verified':False,'scan_complete':False,'can_submit':False}
