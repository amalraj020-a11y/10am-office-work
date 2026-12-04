(() => {
  const nav = document.getElementById('nav');
  if (!nav) return;
  nav.querySelectorAll('a[href^="#"]').forEach(link => link.addEventListener('click', () => {
    if (window.bootstrap && window.innerWidth < 992) bootstrap.Collapse.getOrCreateInstance(nav).hide();
  }));
})();
