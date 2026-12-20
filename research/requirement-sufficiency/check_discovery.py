"""Independent tiny-graph oracle and controls for the research algorithm."""
from itertools import product
import tempfile
import unittest
from pathlib import Path

from discover import API, HERE, discover, experiment, minimum_peak


class Discovery(unittest.TestCase):
    def test_nondeterministic_paths(self):
        # Exhaust every directed graph on three states, including loops. Revisit
        # the same state with different peaks and allow the counter to fall.
        nodes = range(3)
        edges = list(product(nodes, repeat=2))
        values = {0: 0, 1: 2, 2: 1}
        paths = {0: [], 1: ["x"], 2: ["x"]}
        for mask in range(1 << len(edges)):
            graph = {s: {"x": set()} for s in nodes}
            for bit, (src, dst) in enumerate(edges):
                if mask & (1 << bit):
                    graph[src]["x"].add(dst)
            peaks = []
            for suffix in product(nodes, repeat=4):
                path = (0,) + suffix
                if all(b in graph[a]["x"] for a, b in zip(path, suffix)):
                    peaks.append(max(values[s] for s in path))
            if peaks:
                self.assertEqual(minimum_peak(paths, graph, values, ["x"] * 4), min(peaks), mask)
            else:
                with self.assertRaises(ValueError):
                    minimum_peak(paths, graph, values, ["x"] * 4)

    def test_renaming_and_no_partition(self):
        text = (API/"payment_webhook_ambiguity.dsl").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            result = discover(Path(tmp), "renamed", text.replace("shipments", "units")
                              .replace("payments_received", "events"), HERE/"webhook.txt")
        self.assertEqual([c["forbid"] for c in result["candidates"] if c["decision"] == "ask"], ["units > 1"])
        self.assertTrue(all("comparison" not in c for c in result["candidates"]))

    def test_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = {r["model"]: r for r in experiment(Path(tmp))}
        self.assertEqual(rows["blocked"]["stop"], "existing_requirement_loss")
        self.assertEqual(rows["assertion_only"]["stop"], "existing_violation")
        questions = {k: [c["forbid"] for c in r["candidates"] if c["decision"] == "ask"]
                     for k, r in rows.items()}
        self.assertEqual({k: v for k, v in questions.items() if v},
                         {"webhook": ["shipments > 1"], "quota": ["accepted > 2"]})
        for name in ("webhook", "reship_required"):
            item = next(c for c in rows[name]["candidates"] if c["forbid"] == "shipments > 1")
            self.assertEqual(item["same_input"]["outcomes"], [1, 2])
            self.assertTrue(item["same_input"]["separates"])
        self.assertEqual(item["incompatible_sequences"], ["reship"])
        self.assertEqual(rows["retry"]["candidates"][0]["incompatible_sequences"], ["second_retry_path"])


if __name__ == "__main__":
    unittest.main()
