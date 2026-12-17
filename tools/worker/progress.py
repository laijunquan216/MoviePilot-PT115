"""有限任务仅将独立验证过且未重复的业务证据计作进展。"""
def assess(previous, current, idle):
    high = dict(previous)
    gained = []
    for key in ('baseline_fixed','build','native','objects','paths','included','confirmed',
                'browser','regression','dual','delivered'):
        value = current.get(key, 0)
        if type(value) is not int or value < 0:
            raise ValueError(key)
        if value > high.get(key, 0):
            gained.append(key)
            high[key] = value
    return high, gained, 0 if gained else idle+1


def action(stage, marker, changed, ready):
    if marker not in ('PT115_NEXT','PT115_DONE'):
        raise ValueError('incomplete')
    if not changed:
        return 'idle'
    if stage == 4 and not ready:
        return 'partial'
    return 'verify'
