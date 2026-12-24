module.exports = {
  content: ["./src/app/**/knowledge/**/*.{ts,tsx}", "./src/app/**/runs/**/*.{ts,tsx}"],
  corePlugins: { preflight: false },
  theme: {
    extend: {
      colors: {
        surface: "var(--bg-surface)",
        canvas: "var(--bg-canvas)",
        subtle: "var(--border-subtle)",
        ink: "var(--text-primary)",
        muted: "var(--text-secondary)",
      },
    },
  },
};
