mode induction
horizon 6
states start, building, done
initial start
flags folded
counter size 3
counter hits 3
transition regular: start -> building
transition insensitive: start -> building set folded
action lower: state == building and size < 3 => next.size == size + 1 and next.hits == hits + 1
action upper: state == building and size < 3 => next.size == size + 1 and ((folded and next.hits == hits + 1) or (not folded and next.hits == hits))
action other: state == building and size < 3 => next.size == size + 1
transition observe: building -> done
transition stay: done -> done
forbid hits > size
