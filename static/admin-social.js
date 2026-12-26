/* Montana Blotter — social poster console enhancements.
 * - Publish Now opens a confirmation dialog instead of posting immediately.
 * - Copy buttons use the Clipboard API with a select-and-exec fallback. */
(function () {
  'use strict';

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form || !form.getAttribute) return;
    var dialogId = form.getAttribute('data-publish-form');
    if (!dialogId) return;
    // Let the dialog gate the actual POST.
    event.preventDefault();
    var dialog = document.getElementById(dialogId);
    if (dialog && typeof dialog.showModal === 'function') {
      dialog.returnValue = '';
      dialog.showModal();
    } else if (window.confirm('Publish today\'s post to Facebook now?')) {
      form.querySelector('input[name="confirm"]').value = 'yes';
      form.submit();
    }
  });

  document.addEventListener('click', function (event) {
    var closer = event.target.closest('[data-dialog-close]');
    if (closer) {
      var dialog = closer.closest('dialog');
      if (dialog && typeof dialog.close === 'function') dialog.close();
      return;
    }
    var button = event.target.closest('[data-copy-target]');
    if (!button) return;
    var source = document.getElementById(button.getAttribute('data-copy-target'));
    if (!source) return;
    var text = source.innerText || source.textContent || '';
    var done = function () {
      var original = button.textContent;
      button.textContent = 'Copied';
      window.setTimeout(function () { button.textContent = original; }, 1800);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        source.select();
        document.execCommand('copy');
        done();
      });
    } else {
      source.select();
      document.execCommand('copy');
      done();
    }
  });
})();
