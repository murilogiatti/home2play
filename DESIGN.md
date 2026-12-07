# Home2Play interface

The first task is installing and playing a Windows game. Keep the installation path
in this order: choose an installer, confirm its destination, install, then open
the Library to play. Adding an existing folder and adopting games remain separate
choices. Don't run a source just because the user chose or dropped it.

- Present one installed game with one launch path. When the system supports only
  one path, name it as information; do not ask the user to choose. Where both
  paths are available, use the existing recommendation and respect the user's
  explicit choice. Missing support is a constraint, not a second option.
- Use the current Qt components and light/dark palette. Primary actions use the
  existing emphasis; text names the next action. Let explanatory labels wrap.
  Show failure as text and leave a visible way back.
- Group install options with their destination. Keep saves, updates and
  maintenance out of the first-install path. Do not hide confirmations about
  user data or write access.
- Maintain visible focus, native tab order and responsive layout. Verify
  keyboard navigation and Qt offscreen locally, then confirm legibility and
  controller focus on a real Steam Deck before release.
