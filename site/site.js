for (const button of document.querySelectorAll("button[data-copy]")) {
  button.hidden = false;
  const label = button.textContent;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent);
      button.textContent = button.dataset.done;
    } catch {
      getSelection().selectAllChildren(document.getElementById(button.dataset.copy));
      button.textContent = button.dataset.select;
    }
    setTimeout(() => { button.textContent = label; }, 2500);
  });
}

for (const widget of document.querySelectorAll(".replay[data-replay]")) {
  const steps = Array.from(widget.querySelectorAll(".replay-step[data-step]"));
  if (steps.length === 0) continue;

  const controls = widget.querySelector(".replay-controls");
  const status = widget.querySelector(".replay-status");
  const firstBtn = widget.querySelector("[data-replay-act='first']");
  const prevBtn = widget.querySelector("[data-replay-act='prev']");
  const nextBtn = widget.querySelector("[data-replay-act='next']");
  const lastBtn = widget.querySelector("[data-replay-act='last']");
  const progress = widget.querySelector("[data-replay-progress]");
  const dots = Array.from(widget.querySelectorAll(".replay-dot[data-step-target]"));

  let index = 0;

  function render(announce) {
    steps.forEach((el, i) => {
      const active = i === index;
      el.hidden = !active;
      el.classList.toggle("is-active", active);
    });
    dots.forEach((dot, i) => {
      const active = i === index;
      dot.setAttribute("aria-pressed", active ? "true" : "false");
      dot.classList.toggle("is-active", active);
    });
    if (firstBtn) firstBtn.disabled = index === 0;
    if (prevBtn) prevBtn.disabled = index === 0;
    if (nextBtn) nextBtn.disabled = index === steps.length - 1;
    if (lastBtn) lastBtn.disabled = index === steps.length - 1;
    if (progress) {
      const tpl = progress.dataset.template || "Step {n} / {max}";
      progress.textContent = tpl
        .replace("{n}", String(index))
        .replace("{max}", String(steps.length - 1));
    }
    if (announce && status) {
      const summary = steps[index].dataset.announce || "";
      status.textContent = summary;
    }
  }

  function go(nextIndex) {
    const bounded = Math.max(0, Math.min(steps.length - 1, nextIndex));
    if (bounded === index) return;
    index = bounded;
    render(true);
  }

  if (controls) controls.hidden = false;
  widget.classList.add("is-enhanced");

  if (firstBtn) firstBtn.addEventListener("click", () => go(0));
  if (prevBtn) prevBtn.addEventListener("click", () => go(index - 1));
  if (nextBtn) nextBtn.addEventListener("click", () => go(index + 1));
  if (lastBtn) lastBtn.addEventListener("click", () => go(steps.length - 1));
  dots.forEach((dot) => {
    dot.addEventListener("click", () => {
      const target = Number(dot.dataset.stepTarget);
      if (!Number.isNaN(target)) go(target);
    });
  });

  widget.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const tag = event.target && event.target.tagName ? event.target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      go(index - 1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      go(index + 1);
    } else if (event.key === "Home") {
      event.preventDefault();
      go(0);
    } else if (event.key === "End") {
      event.preventDefault();
      go(steps.length - 1);
    }
  });

  render(false);
}
