"""离线执行夹具：合成目录，仅供临时状态回归，绝非实机目录证据。"""
def catalog(race="moonlight", ids=("hard","very_hard","extreme")):
    return dict(schema="daily_difficulty_catalog/1",race=race,complete=True,
        observed_at="2026-12-03T12:00:00+00:00",
        evidence=[dict(frame="synthetic-test-only.png",sha256="0"*64)],
        options=[dict(id=v,label=v.upper().replace("_"," "),available=True) for v in ids])
