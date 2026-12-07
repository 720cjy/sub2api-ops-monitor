(() => {
  const key = 'sub2api-ops-theme';
  const root = document.documentElement;
  const applyTheme = (value) => {
    root.dataset.hubTheme = value === 'dark' ? 'dark' : 'light';
    document.querySelector('.hub-theme-toggle')?.setAttribute(
      'aria-pressed', String(root.dataset.hubTheme === 'dark')
    );
  };

  try {
    applyTheme(localStorage.getItem(key));
  } catch {
    applyTheme(null);
  }

  document.addEventListener('DOMContentLoaded', () => {
    const toggle = document.querySelector('.hub-theme-toggle');
    applyTheme(root.dataset.hubTheme);
    toggle.addEventListener('click', () => {
      applyTheme(root.dataset.hubTheme === 'dark' ? 'light' : 'dark');
      try {
        localStorage.setItem(key, root.dataset.hubTheme);
      } catch {
        // Keep the current page usable if browser storage is unavailable.
      }
    });
  });
  window.addEventListener('storage', (event) => {
    if (event.key === key || event.key === null) applyTheme(event.newValue);
  });
})();
