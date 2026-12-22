# Your structure: unit tests at the centre

Build the suite the way an experienced developer would with pytest: direct tests of each requirement, boundary values,
sequences of calls where state matters, fakes for the injected ports, parametrization. You may use Hypothesis,
including its stateful testing, wherever you think it earns its place.

`check.sh unit` runs everything, for example:

```sh
cd "$(dirname "$0")" && PYTHONPATH="$SERVICE_DIR" "$PYTHON" -m pytest -q -p no:cacheprovider .
```

`XIRYU` is not used.
