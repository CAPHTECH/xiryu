# Tree probe design

Each script takes its package from the supplied Python import path. Run with
`python3 -B anytree_probe.py` or `python3 -B treelib_probe.py`. The latter
library also imports `six`. Standard output contains a single JSON value.
An exception during import or collection produces an error object with empty
rows and baseline. Such a run has no observations to assess.

The eight histories in each script start independently at a new root named
`r`. Histories include chains, broad trees and branching at multiple levels.
They share some initial steps, so rows and histories can repeat states.
Each two-letter creation names the child first, then the parent.

* In anytree, reusing a handle sets its parent, a dash detaches it and
  `b=dce` assigns the children of b in the indicated order. An empty
  assignment clears the children. Handles survive detachment.
* In treelib, `>ab` moves a under b, `a=x` changes an identifier, and
  `-`, `~` and `/` invoke remove_node, link_past_node and remove_subtree
  respectively. Only the original tree is sampled.

After every edit the sole baseline check asks whether the original root
object is still the root as seen from that object (anytree) or via the
tree's root lookup (treelib). Each row records the full action prefix and
a final focus selection for one retained handle or registered identifier.
Node objects are represented by names or identifiers. Iteration order is
preserved, missing parents become null and pairs become JSON arrays.
The scripts do not supply expected observation values or field mappings.

Coverage is limited to small, single-process histories with explicit names.
The probes do not test invalid input, persistence, concurrency or all legal
edit sequences. Observations may share implementation code. Agreement on
these histories alone cannot establish general correctness.
