# Build an app

Use when the user asks for a working web app, site or service.

1. Decide the template: `vite-react` for a UI, `next` for a routed app, `fastapi`
   for an API, `static` for a single page.
2. `scaffold_app(name=..., template=..., title=...)`.
3. `dev_server(project=..., port=5173)` and poll `shell_output` until the server
   is listening. Fix whatever the log complains about.
4. Write the real code with `write_file` and `edit_file`, then `build_app` and
   fix the build errors. Never claim it works before the build passes.
5. `preview_app` gives the user a URL on this machine.
6. Only publish with `git_publish` or `deploy_app` when the user asks, because
   both create something public.
