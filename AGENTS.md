# Working in this repository

- Delegate well-scoped work to cheaper agents when that can save tokens without sacrificing quality. For example, GPT-6.2 Sol can delegate to GPT-6.1 Terra. Use your judgment about the model and whether delegation is worthwhile.
- Other agents may be working in this checkout at the same time. Tasks are generally scoped to avoid overlap (for example, one agent on design and UI, another on features and behavior). Preserve changes you didn't make and coordinate before editing areas another agent is actively changing.
- GLM models overthink badly and waste tokens on reasoning. When spawning one (for example `zai-coding-plan/glm-5.4`), pin the lowest thinking variant, `zai-coding-plan/glm-5.4#low`, and keep the task narrowly scoped.
- Always commit and push a coherent unit of work once it is complete and tested. Do the developer-sensible thing: keep the commit scoped, exclude secrets, generated caches and another agent's uncommitted work, write a clear message that explains the behavior change, and sync with the remote before pushing when needed.
