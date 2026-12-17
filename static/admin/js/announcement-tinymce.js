(function () {
  "use strict";

  function initializeAnnouncementEditor() {
    if (typeof tinymce === "undefined") {
      return;
    }

    tinymce.init({
      selector: "#id_message",
      height: 320,
      menubar: false,
      plugins: "lists link",
      toolbar:
        "undo redo | bold italic underline | bullist numlist | link | removeformat",
      browser_spellcheck: true,
      branding: false,
      promotion: false,
      content_style:
        "body { font-family: Inter, Arial, sans-serif; font-size: 14px; }",
      setup: function (editor) {
        editor.on("change", function () {
          editor.save();
        });
      },
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeAnnouncementEditor);
  } else {
    initializeAnnouncementEditor();
  }
})();
