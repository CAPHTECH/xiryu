use qtrial::Queue;

#[test]
fn direct() {
    for path in ["ab---", "b!a-", "bb-a-", "ba!-"] {
        let mut q = Queue::new();
        let mut reference = std::collections::VecDeque::new();
        let check = |q: &Queue<char>, r: &std::collections::VecDeque<char>| {
            assert_eq!(q.len(), r.len());
            assert_eq!(q.is_empty(), r.is_empty());
            assert_eq!(q.peek_front(), r.front());
            assert_eq!(q.peek_back(), r.back());
        };
        check(&q, &reference);
        for op in path.chars() {
            match op {
                '-' => assert_eq!(q.dequeue(), reference.pop_front()),
                '!' => { q.drain(); reference.clear(); }
                _ => { q.enqueue(op); reference.push_back(op); }
            }
            check(&q, &reference);
        }
    }
}
