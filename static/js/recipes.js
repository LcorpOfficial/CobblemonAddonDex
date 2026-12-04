(() => {
  const slots = [...document.querySelectorAll('.recipe-slot')]
    .filter(slot => slot.querySelectorAll('.recipe-alternative').length > 1);
  if (!slots.length) return;
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const visible = new Set();
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => entry.isIntersecting ? visible.add(entry.target) : visible.delete(entry.target));
  });
  slots.forEach(slot => observer.observe(slot));
  const timer = setInterval(() => {
    if (document.hidden || reducedMotion.matches) return;
    visible.forEach(slot => {
      if (slot.matches(':hover, :focus-within')) return;
      const options = [...slot.querySelectorAll('.recipe-alternative')];
      const current = options.findIndex(option => !option.hidden);
      options[current].hidden = true;
      options[(current + 1) % options.length].hidden = false;
    });
  }, 1800);
  addEventListener('pagehide', () => { clearInterval(timer); observer.disconnect(); }, { once: true });
})();
