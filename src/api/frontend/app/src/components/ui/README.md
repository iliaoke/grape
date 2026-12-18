# Grape UI Components

The workspace and standalone views use the shared design tokens in `src/styles/global/tokens.css`. Light, dark and system preferences share the same component geometry.

- Use semantic color, spacing, typography and radius tokens.
- Use solid surfaces with subtle borders. Reserve strong shadows for floating surfaces.
- Use the brand accent for primary actions and selection; keep status colors meaningful.
- Name components with the `AG` prefix and their classes with the `a-` prefix.

| Component | Purpose |
| --- | --- |
| AGButton | Primary, secondary and destructive actions |
| AGCard | Content surface |
| AGInput, AGSelect, AGLazySelect | Form controls |
| AGModal, AGDrawer | Overlays |
| AGToast, AGPill | Feedback and status |
| AGTable | Tabular data, custom cell slots |
| AGNav | Navigation |

Use `grapeThemeMode` to retain the user's theme preference. Shared CSS provides the palette; component styles consume it.
