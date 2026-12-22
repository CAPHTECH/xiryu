"""Run the nose-era zero-argument wrappers directly, without fixture injection."""
import runpy
import sys
import unittest

path, _, name = sys.argv[1].partition("::")
tests = runpy.run_path(path)
suite = unittest.TestSuite(unittest.FunctionTestCase(fn) for key, fn in tests.items()
                           if key.startswith("test_") and (not name or name == key))
if not suite.countTestCases():
    raise ValueError("empty test selection")
sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())
