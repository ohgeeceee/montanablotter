/* Montana Blotter — admin site console helpers.
 * Small, progressive enhancements only: destructive forms ask for confirmation
 * and nothing here depends on network access or secrets. */
(function () {
  'use strict';

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form || !form.getAttribute) return;
    var message = form.getAttribute('data-confirm');
    if (!message) return;
    // Let the browser's own confirmation handle the gate; this keeps the
    // check in one place for every destructive form in the admin console.
    if (!window.confirm(message)) {
      event.preventDefault();
    }
  });

  // Auto-dismiss flash messages after a few seconds (progressive enhancement).
  window.addEventListener('DOMContentLoaded', function () {
    var flashes = document.querySelectorAll('.adm-flash--success, .adm-flash--error, .adm-flash--warning');
    flashes.forEach(function (node) {
      window.setTimeout(function () {
        if (node && node.parentNode) {
          node.style.transition = 'opacity 300ms ease';
          node.style.opacity = '0';
          window.setTimeout(function () {
            if (node.parentNode) node.parentNode.removeChild(node);
          }, 320);
        }
      }, 8000);
    });
  });
})();
