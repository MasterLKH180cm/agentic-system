# Workflow dashboard

Open [the dashboard](http://127.0.0.1:8001/) with the API running and the UI feature enabled. The API applies feature switches to the template, then authorizes the exact CSS and JavaScript with CSP hashes. Browser credentials stay in memory.

- [index.html](index.html) defines the page.
- [style.css](style.css) controls presentation.
- [entry.json](entry.json) declares the order of the [JavaScript sources](js/). Each file must be valid JavaScript. They share one private function scope.
- Edit this directory directly. The Python wheel and Docker image include the same sources without an npm build. Run the service to preview the UI.
