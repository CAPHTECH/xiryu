"""Expected CLI observations for the two known changes."""


def check(report, regression):
    expected = "CONFORMANCE_VIOLATED" if regression else "CONFORMS"
    assert report["result"] == expected and report["counts"][expected] == 2
    assert report["case_count"] == 1 and len(report["differences"]) == 2
    assert {row["only_in"] for row in report["differences"]} == {"old", "model"}
    for row in report["differences"]:
        assert row["old"]["status"] == "PASS"
        if regression:
            assert row["model"] == dict(status=expected, failure_step=2,
                                        failure_action="edit_apply", reason="ENABLED_REJECTED")
        else:
            assert row["model"]["status"] == "PASS"
