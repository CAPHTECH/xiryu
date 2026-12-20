"""Paired fault hypotheses on public FIFO methods, one edit per source copy."""
# tag, TS method/fragment/replacement, Rust method/fragment/replacement
push = "return this.list.add(elem);"
take = "self.elements.pop_front()"
put = "self.elements.push_back(value)"
remove = "this.list.removeElementAtIndex(0);"
clear = "self.elements.clear();"
edits = [
 ("cap_two", ("enqueue",push,"if (this.list.size() >= 2) return true; "+push),
  ("enqueue",put,"if self.elements.len() < 2 { "+put+" }")),
 ("prepend", ("enqueue",push,"return this.list.add(elem, 0);"), ("enqueue",put,"self.elements.push_front(value)")),
 ("drop_push", ("enqueue",push,"return true;"), ("enqueue",put,"drop(value)")),
 ("cap_one", ("enqueue",push,"if (this.list.size() >= 1) return true; "+push),
  ("enqueue",put,"if self.elements.len() < 1 { "+put+" }")),
 ("pop_back", ("dequeue","const el = this.list.first();\n            "+remove,
                "const el = this.list.last();\n            this.list.removeElementAtIndex(this.list.size()-1);"),
  ("dequeue",take,"self.elements.pop_back()")),
 ("pop_lost_return", ("dequeue","return el;","return undefined;"),
  ("dequeue",take,take+"; None")),
 ("pop_last_lost_return", ("dequeue","return el;","return this.list.size() === 0 ? undefined : el;"),
  ("dequeue",take,"let v = "+take+"; if self.elements.is_empty() { None } else { v }")),
 ("pop_skip_single", ("dequeue","!== 0","> 1"), ("dequeue",take,"if self.elements.len() > 1 { "+take+" } else { None }")),
 ("peek_tail", ("peek","this.list.first()","this.list.last()"), ("peek_front","self.elements.front()","self.elements.back()")),
 ("peek_skip_single", ("peek","!== 0","> 1"), ("peek_front","self.elements.front()","if self.elements.len() > 1 { self.elements.front() } else { None }")),
 ("equivalent_control", ("peek","return undefined;","return this.list.last();"),
  ("peek_front","self.elements.front()","self.elements.front().or_else(|| self.elements.back())")),
 ("length_plus_one", ("size","this.list.size()","this.list.size()+1"), ("len","self.elements.len()","self.elements.len()+1")),
 ("singleton_empty", ("isEmpty","<= 0","<= 1"), ("is_empty","self.elements.is_empty()","self.elements.len() <= 1")),
 ("skip_clear", ("clear","this.list.clear();","return;"), ("drain",clear,"return;")),
 ("clear_only_first", ("clear","this.list.clear();",remove), ("drain",clear,take+";")),
 ("clear_skip_single", ("clear","this.list.clear();","if (this.list.size()>1) this.list.clear();"),
  ("drain",clear,"if self.elements.len()>1 { "+clear+" }")),
]
