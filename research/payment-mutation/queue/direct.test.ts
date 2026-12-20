import {test, expect} from "vitest"
import Queue from "./src/lib/Queue"

for (const path of ["ab---","b!a-","bb-a-","ba!-"]) {
  test(path, () => {
    const q = new Queue<string>(), ref: string[] = []
    function check() {
      const items: string[] = []
      q.forEach(x => { items.push(x) })
      expect(q.size()).toBe(ref.length)
      expect(q.isEmpty()).toBe(!ref.length)
      expect(q.peek()).toBe(ref[0])
      expect(items.at(-1)).toBe(ref.at(-1))
    }
    check()
    for (const op of path) {
      if (op === "-") expect(q.dequeue()).toBe(ref.shift())
      else if (op === "!") { q.clear(); ref.length = 0 }
      else { expect(q.enqueue(op)).toBe(true); ref.push(op) }
      check()
    }
  })
}
