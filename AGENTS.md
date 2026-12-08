# Working in this repository

- Delegate well-scoped work to cheaper agents when that can save tokens without sacrificing quality. For example, GPT-6.2 Sol can delegate to GPT-6.1 Terra. Use your judgment about the model and whether delegation is worthwhile.
- Other agents may be working in this checkout at the same time. Tasks are generally scoped to avoid overlap (for example, one agent on design and UI, another on features and behavior). Preserve changes you didn't make and coordinate before editing areas another agent is actively changing.
- GLM models overthink badly and waste tokens on reasoning. When spawning one (for example `zai-coding-plan/glm-5.4`), pin the lowest thinking variant, `zai-coding-plan/glm-5.4#low`, and keep the task narrowly scoped.
- Always commit and push a coherent unit of work once it is complete and tested. Do the developer-sensible thing: keep the commit scoped, exclude secrets, generated caches and another agent's uncommitted work, write a clear message that explains the behavior change, and sync with the remote before pushing when needed.

## UI conventions

- Every human input reads top to bottom as **label → description → control**: put the label first, any description directly below it, and the input, select or combobox under both. Never put a hint or description below the control, and never rely on placeholder text as the label. If a surrounding heading already repeats the label, hide the visible label but keep it for assistive technology and show the description above the control.
- Reserve `size="small"` for controls inside DataGrid rows, action cells and other dense table chrome. Use the default (medium) size for page-level actions, settings, forms and dialogs.
- Settings that can be changed in place autosave through the shared `useAutosave` hook. Do not add Save or Clear buttons when a debounced write can do the job; clearing all fields is how an optional value is removed.
- List state (search, filter, page, sort) belongs in the URL through `useListQuery`, so reloads and shared links keep the same view.
- Call the outermost model source an **entrypoint** (`openrouter`, `zai-coding-plan`, `opencode-go`). A model is `<entrypoint>/<model id>`. Reserve **provider** for the upstream author inside an OpenRouter id such as `z-ai` in `z-ai/glm-...`.
