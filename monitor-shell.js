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
    const icons = {
      pulse: 'M2 12h5l3-9 4 18 3-9h5',
      grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
      users: 'M16 20v-1a5 5 0 0 0-5-5H7a5 5 0 0 0-5 5v1M13 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M17 4a3.5 3.5 0 0 1 0 7M18 14a5 5 0 0 1 4 5v1',
      chart: 'M4 3v17h17M9 15v-5m5 5V5m5 10V8',
      moon: 'M20 14A8 8 0 0 1 10 4a8.5 8.5 0 1 0 10 10Z',
      refresh: 'M21 4v6h-6M3 20v-6h6M4.5 8A8 8 0 0 1 20 9l1 1M3 14l1 1a8 8 0 0 0 15.5 1'
    };
    for (const target of document.querySelectorAll('[data-icon]')) {
      const path = icons[target.dataset.icon];
      if (typeof path === 'string') target.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24"><path d="'+path+'"/></svg>';
    }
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
