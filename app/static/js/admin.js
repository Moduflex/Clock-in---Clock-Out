/* Small conveniences for the back office. Everything here also works without
 * JavaScript: the filter forms keep a Show button, and the menu is a <details>.
 */
(function () {
    "use strict";

    document.querySelectorAll("form[data-auto-submit]").forEach(function (form) {
        var button = form.querySelector("button[type=submit]");
        if (button) {
            button.hidden = true;
        }
        form.addEventListener("change", function () {
            form.submit();
        });
    });

    var menu = document.querySelector(".mf-nav-more");
    if (menu) {
        document.addEventListener("click", function (event) {
            if (!menu.contains(event.target)) {
                menu.open = false;
            }
        });
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && menu.open) {
                menu.open = false;
                menu.querySelector("summary").focus();
            }
        });
    }
}());
