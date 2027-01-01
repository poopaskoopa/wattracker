// Observe native navigation without intercepting it or changing form data.
(() => {
    const status = document.getElementById("navigation-status");
    let timer;
    function clear() {
        clearTimeout(timer);
        status.textContent = "";
    }
    function show(message) {
        clear();
        status.textContent = message;
        // A stopped navigation or a non-page response may never fire pageshow.
        timer = setTimeout(clear, 30000);
    }
    window.addEventListener("pageshow", clear);
    window.addEventListener("keydown", event => {
        if (event.key === "Escape") clear();
    });

    window.addEventListener("click", event => {
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey ||
            event.metaKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest("a[href]");
        if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self") ||
            link.origin !== location.origin || /\/download(\.zip)?$/.test(link.pathname)) return;
        if (link.pathname === location.pathname && link.search === location.search &&
            link.href.includes("#")) return;
        show("Loading…");
    });

    window.addEventListener("submit", event => {
        const form = event.target;
        if (event.defaultPrevented || form.method === "dialog" ||
            (form.target && form.target !== "_self") ||
            new URL(form.action).origin !== location.origin) return;
        show(form.method === "post" ? "Working…" : "Loading…");
    });
})();
