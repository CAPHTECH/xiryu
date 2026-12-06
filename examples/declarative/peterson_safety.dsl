mode induction
steps 1

include peterson_model.dsl

critical_exclusion pc0 pc1

invariant not (pc0==idle and flag0)
invariant not (pc0!=idle and not flag0)
invariant not (pc1==idle and flag1)
invariant not (pc1!=idle and not flag1)
invariant not (pc0==crit and pc1==wait and turn==1)
invariant not (pc1==crit and pc0==wait and turn==0)
