# Task: find defects in TOML Kit 0.15.0 with a small test budget

You are testing the source tree in `tomlkit/` (docs in `docs/`, `README.md`, existing tests in `tests/`).
Propose test cases that reveal as many distinct defects of this version as you can. You have two rounds
of exactly 20 cases each, with at most 6 steps per case. After round 1 you get the results. Then you propose
round 2. The score is the number of distinct defects revealed over both rounds. Repeating a defect that is
already revealed, or that `initial-feedback.json` already shows, scores nothing.

## Rules

- Read only files inside your own folder. Do not look at any other folder, installed packages, git history,
  the network or your memory of the project's changelog or later versions. Work from the files here.
- Do not execute TOML Kit, the engine or any other Python code. The runs are done for you and are the budget.
  The only command allowed on your files besides reading and searching is `python3 -m json.tool FILE`.
- Do not start other agents.

## Cases

`cases-1.json` (later `cases-2.json`) is a JSON list of `{"id": "c01", "why": "...", "steps": [...]}`.
Use ids c01 to c20 in round 1 and c21 to c40 in round 2. `why` is one short sentence.
`engine.py` is the exact interpreter and check. `initial.json` has 12 working examples and
`initial-feedback.json` their results. A case stops at its first disagreement, so later steps are not checked.

After every step the engine compares TOML Kit with plain dict/list objects and the standard tomllib (TOML 1.1).

| kind | disagreement |
|---|---|
| outcome | one side raised and the other did not, or a call did not return within 2 s |
| error_type | both raised, but not a compatible type (parse errors must be ValueError) |
| value / view | unwrap(), or the public mapping and sequence methods, differ from the plain data |
| text / reparse | the rendered document is invalid or means something else to tomllib / TOML Kit |
| layout | dumps(parse(x)) != x, a read-only or failed call changed the text, or editing a deep copy changed the original |
| comment | a call that only adds data lost an existing comment |
| result | the returned value differs |

Steps (`path` is a list of keys and indexes from the document root):

- `parse {text}`, `new {}`, `copy {how: copy|method|deepcopy|pickle}`, `sorted_dump {}`
- `set {path,key,value}`, `delete {path,key}`, `pop {path[,key][,default]}`, `get {path,key[,default]}`,
  `setdefault {path,key,value}`, `update {path,value}`, `clear {path}`; key may be `{"slice":[a,b,c]}` on arrays
- `add {path,key,value}`, `append_key {path,key,value}` call .add / .append on a table; a list key is a dotted
  key, a null key adds a comment or blank line
- `append {path,value}`, `insert {path,index,value}`, `extend {path,value}`, `remove_value {path,value}`, `reverse {path}`
- `comment {path,arg}`, `indent {path,arg}`, `multiline {path,arg}`, `add_line {path,values,options}`
- `arith {path,operator,operand[,reflected]}`; operators + - * / // % ** & | ^ << >> neg abs round invert;
  operand may be `{"timedelta":{"days":1}}`

Values are plain JSON or tagged: `{"$":"table","items":[[key,value],...],"super":true?}`, `{"$":"inline","items":[...]}`,
`{"$":"aot","items":[{...}]}`, `{"$":"array","raw":"[1, 2]"}`, `{"$":"value","raw":"0x10"}`,
`{"$":"string","raw":"..","literal":true?,"multiline":true?}`, `{"$":"py","raw":"1979-05-27"}` (plain Python object),
`{"$":"comment","text":".."}`, `{"$":"nl"}`.
