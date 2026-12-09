// AI Key Manager - Client Interactions

document.addEventListener('DOMContentLoaded', () => {
  // 1. Initialize Lucide Icons
  if (typeof lucide !== 'undefined') {
    lucide.createIcons();
  }

  // 2. Mobile Sidebar Toggle
  const sidebar = document.getElementById('appSidebar');
  const toggleBtn = document.getElementById('sidebarToggle');
  const closeBtn = document.getElementById('sidebarClose');
  const overlay = document.getElementById('sidebarOverlay');

  function openSidebar() {
    if (!sidebar) return;
    sidebar.classList.add('show');
    if (overlay) overlay.classList.remove('d-none');
    document.body.classList.add('sidebar-open');
  }

  function closeSidebar() {
    if (!sidebar) return;
    sidebar.classList.remove('show');
    if (overlay) overlay.classList.add('d-none');
    document.body.classList.remove('sidebar-open');
  }

  if (toggleBtn && sidebar) {
    toggleBtn.addEventListener('click', () => {
      if (sidebar.classList.contains('show')) {
        closeSidebar();
      } else {
        openSidebar();
      }
    });
  }

  if (closeBtn) {
    closeBtn.addEventListener('click', closeSidebar);
  }

  if (overlay) {
    overlay.addEventListener('click', closeSidebar);
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && sidebar && sidebar.classList.contains('show')) {
      closeSidebar();
    }
  });

  if (sidebar) {
    sidebar.querySelectorAll('.nav-item-link').forEach(link => {
      const label = link.querySelector('span');
      if (label && !link.title) {
        link.title = label.textContent.trim();
      }
      link.addEventListener('click', () => {
        if (window.innerWidth < 992) closeSidebar();
      });
    });
  }

  // 2b. Desktop Sidebar Collapse Toggle
  const collapseBtn = document.getElementById('sidebarCollapseBtn');
  if (collapseBtn) {
    collapseBtn.addEventListener('click', () => {
      const collapsed = document.documentElement.classList.toggle('sidebar-collapsed');
      localStorage.setItem('ai_km_sidebar_collapsed', collapsed ? 'true' : 'false');
      window.dispatchEvent(new Event('resize'));
    });
  }

  // 3. Copy to Clipboard
  document.querySelectorAll('.copy-btn').forEach(btn => {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      const text = this.getAttribute('data-copy');
      if (text) {
        navigator.clipboard.writeText(text).then(() => {
          const original = this.innerHTML;
          this.innerHTML = '<span class="text-success small fw-semibold">Copied</span>';
          setTimeout(() => {
            this.innerHTML = original;
            if (typeof lucide !== 'undefined') lucide.createIcons();
          }, 1500);
        });
      }
    });
  });

  // 4. Mask / Reveal Sensitive Identifiers by Default
  document.querySelectorAll('.btn-reveal-secret').forEach(btn => {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      const targetId = this.getAttribute('data-target');
      const span = document.getElementById(targetId);
      if (!span) return;

      const isMasked = span.getAttribute('data-masked') !== 'false';
      const realVal = span.getAttribute('data-value') || '';
      const maskedVal = span.getAttribute('data-masked-value') || '••••••••••••';

      if (isMasked) {
        span.textContent = realVal;
        span.setAttribute('data-masked', 'false');
        this.title = 'Hide identifier';
      } else {
        span.textContent = maskedVal;
        span.setAttribute('data-masked', 'true');
        this.title = 'Reveal identifier';
      }
    });
  });

  // 5. Client-Side Table Row Filtering
  const clientFilterInput = document.getElementById('clientTableSearch');
  if (clientFilterInput) {
    clientFilterInput.addEventListener('input', function () {
      const val = this.value.toLowerCase();
      document.querySelectorAll('.filterable-row').forEach(row => {
        const text = row.innerText.toLowerCase();
        row.style.display = text.includes(val) ? '' : 'none';
      });
    });
  }

  // 6. Horizontal Table Scroll Indicator, Top Scrollbar, Arrow Buttons & Drag-to-Pan
  document.querySelectorAll('[data-table-scroll]').forEach(container => {
    const viewport = container.querySelector('[data-scroll-viewport]');
    const scrollBar = container.querySelector('[data-scroll-bar]');
    const topScrollbar = container.querySelector('[data-top-scrollbar]');
    const topInner = container.querySelector('[data-top-scrollbar-inner]');
    const leftBtn = container.querySelector('[data-scroll-left]');
    const rightBtn = container.querySelector('[data-scroll-right]');
    if (!viewport) return;

    let isSyncing = false;

    function updateScrollState() {
      const overflow = viewport.scrollWidth - viewport.clientWidth > 2;
      if (scrollBar) scrollBar.classList.toggle('d-none', !overflow);
      if (topScrollbar) topScrollbar.classList.toggle('d-none', !overflow);
      if (topInner) topInner.style.width = `${viewport.scrollWidth}px`;

      const atStart = viewport.scrollLeft <= 2;
      const atEnd = viewport.scrollLeft + viewport.clientWidth >= viewport.scrollWidth - 2;
      container.classList.toggle('has-scroll-left', overflow && !atStart);
      container.classList.toggle('has-scroll-right', overflow && !atEnd);

      if (leftBtn) leftBtn.disabled = atStart;
      if (rightBtn) rightBtn.disabled = atEnd;
    }

    viewport.addEventListener('scroll', () => {
      if (!isSyncing && topScrollbar) {
        isSyncing = true;
        topScrollbar.scrollLeft = viewport.scrollLeft;
        isSyncing = false;
      }
      updateScrollState();
    });

    if (topScrollbar) {
      topScrollbar.addEventListener('scroll', () => {
        if (!isSyncing) {
          isSyncing = true;
          viewport.scrollLeft = topScrollbar.scrollLeft;
          isSyncing = false;
        }
      });
    }

    if (leftBtn) {
      leftBtn.addEventListener('click', () => {
        viewport.scrollBy({ left: -260, behavior: 'smooth' });
      });
    }

    if (rightBtn) {
      rightBtn.addEventListener('click', () => {
        viewport.scrollBy({ left: 260, behavior: 'smooth' });
      });
    }

    // Click-and-drag horizontal panning
    let isDown = false;
    let startX = 0;
    let startScrollLeft = 0;

    viewport.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      if (e.target.closest('a, button, input, select, textarea, .modal')) return;
      isDown = true;
      startX = e.pageX;
      startScrollLeft = viewport.scrollLeft;
      viewport.classList.add('is-dragging');
    });

    window.addEventListener('mouseup', () => {
      if (!isDown) return;
      isDown = false;
      viewport.classList.remove('is-dragging');
    });

    viewport.addEventListener('mousemove', (e) => {
      if (!isDown) return;
      const dx = e.pageX - startX;
      if (Math.abs(dx) > 4) {
        e.preventDefault();
        viewport.scrollLeft = startScrollLeft - dx;
      }
    });

    window.addEventListener('resize', updateScrollState);
    updateScrollState();
  });

  // 8. Auto-dismiss Flash Alerts after 3.5s (pause on hover)
  document.querySelectorAll('.auto-dismiss-alert').forEach(alertEl => {
    let timerId = null;
    const dismiss = () => {
      if (typeof bootstrap !== 'undefined' && bootstrap.Alert) {
        bootstrap.Alert.getOrCreateInstance(alertEl).close();
      } else {
        alertEl.classList.remove('show');
        setTimeout(() => alertEl.remove(), 200);
      }
    };
    const startTimer = () => {
      timerId = setTimeout(dismiss, 3500);
    };
    alertEl.addEventListener('mouseenter', () => {
      if (timerId) clearTimeout(timerId);
    });
    alertEl.addEventListener('mouseleave', startTimer);
    startTimer();
  });

  // 9. Portal Bootstrap modals to document.body so card backdrop-filter never traps them behind the backdrop
  document.addEventListener('show.bs.modal', (e) => {
    if (e.target && e.target.parentNode !== document.body) {
      document.body.appendChild(e.target);
    }
  });

  // 10. Omnitrix Loader Lifecycle
  const omnitrixLoader = document.getElementById('omnitrixLoader');
  if (omnitrixLoader) {
    const hideLoader = () => omnitrixLoader.classList.add('is-hidden');
    const showLoader = () => omnitrixLoader.classList.remove('is-hidden');

    // Fade out quickly once initial DOM is ready
    requestAnimationFrame(() => setTimeout(hideLoader, 180));
    window.addEventListener('pageshow', hideLoader);

    // Show on internal page navigation (skip downloads, anchors, modals, new tabs)
    document.addEventListener('click', (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const link = e.target.closest('a[href]');
      if (!link) return;
      const href = link.getAttribute('href') || '';
      if (
        !href ||
        href.startsWith('#') ||
        href.startsWith('javascript:') ||
        link.target === '_blank' ||
        link.hasAttribute('download') ||
        link.hasAttribute('data-bs-toggle') ||
        href.includes('/export') ||
        href.includes('/download')
      ) {
        return;
      }
      showLoader();
    });

    // Show on form submissions
    document.addEventListener('submit', (e) => {
      if (e.defaultPrevented) return;
      showLoader();
    });
  }
});
