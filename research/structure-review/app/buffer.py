"""A bounded recent-items list. Keep at most three equal samples."""
data = []


def reset():
    data.clear()


def put():
    if len(data) < 3:
        data.append(1)


def step(action):
    if action == "put":
        put()
    elif action == "clear":
        reset()
    else:
        raise ValueError(action)
    return "applied", None


def snapshot():
    return {"present": bool(data)}
