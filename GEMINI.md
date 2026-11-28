# GEMINI Rules for this Workspace

- **Production Web App**: This repository powers a production‑grade web application. All code changes are assumed to run in a live environment.
- **Mobile‑Responsive**: Every UI or styling modification must maintain full mobile responsiveness. Use Tailwind utilities or responsive CSS breakpoints to guarantee a seamless experience on phones, tablets, and desktops.
- **Secrets Management**: Sensitive values (API keys, DB credentials, etc.) must never be hard‑coded. Store them exclusively in a `.env` file and reference them via `os.getenv` (or equivalent) in the code.
- **Browser Verification**: Before marking any feature as complete, open the affected page in a browser (e.g., via the built‑in FastAPI static routes) and manually verify that the functionality works and remains responsive.

*These rules are enforced by the Antigravity engine and should be adhered to for every pull request.*