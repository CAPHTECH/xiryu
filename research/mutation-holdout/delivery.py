"""Small delivery fixture. The first attempt and redelivery take different paths."""
s = {}


def reset():
    s.update(state="open", packed=False, signed=False, attempts=0)


def step(action):
    if action == "pack" and s["state"] == "open":
        s["packed"] = True
        s["state"] = "ready"
    elif action == "try_delivery" and s["state"] == "ready" and s["attempts"] < 2:
        if s["attempts"] == 0:
            s["attempts"] += 1
        else:
            s["attempts"] += 1
    elif action == "sign" and s["state"] == "ready" and s["attempts"] == 2:
        s["signed"] = True
        s["state"] = "delivered"
    else:
        return "rejected", None
    return "applied", None


if __name__ == "__main__":
    from stdio_driver import serve
    serve(reset, step, s.copy)
