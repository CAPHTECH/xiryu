
## Your deliverable: a simple independent model and call sequences

`lockstep.py` runs every call on pydash and on your model and compares, after every step, the returned value,
the exception type and all variables (so unexpected mutation is noticed). You never write expected values per case.

1. `model.py`: for every pydash function you use, a plain Python function with the same name and signature that
   implements the documented behaviour as simply as possible, including documented mutation of its arguments.
   Do not import pydash. Derive it from the documentation, not from a guess about the implementation.
2. `cases.py`: the 10 cases.

       from lockstep import C, S, V
       CASES = [
           C("c01", {"xs": [1, 2, 1]}, [S("pull", V("xs"), 1, into="ys"), S("chunk", V("ys"), 2)]),
       ]

   `C(id, variables, steps)`, `S(function_name, *args, into=None, **kwargs)`, `V(name)` passes a variable.
   `S(V("f"), 3)` calls a callable stored earlier with `into="f"`; that counts as a call. Values are ordinary Python.

Read `lockstep.py` for the exact comparison. You may check the model alone with plain Python.
Reply with one short paragraph on how you chose the cases and built the model.
