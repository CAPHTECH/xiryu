from service import clear as reset, extend, items


def step(action):
    if action == "extend":
        extend([1])
    elif action == "clear":
        reset()
    else:
        raise ValueError(action)
    return "applied", None


def snapshot():
    return {"present": bool(items)}
