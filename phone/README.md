# Phone dashboard

This directory contains only the static dashboard interface for Vercel. It does not contain homework, timetable data, Ollama, or the Mac API. The iPad connects directly to the Mac's private Tailscale HTTPS address after Tailscale is set up on both devices.

Deploy this directory as the Vercel project root. Keep the production project private if the Vercel account supports access protection; the Mac API itself remains restricted to the Tailscale network and an explicit browser-origin allowlist.

When changing the dashboard, copy `../dashboard/index.html` to `phone/index.html` before deployment.
