// Presentation variants of the two-action quote desk, selected with ?ui=NAME.
// A variant changes only accessible names, control order and optional help text.
// Behavior is fixed in app.js: "final" submits POST /api/quotes (persisted quote),
// "preview" reads GET /api/estimate (read-only, nothing saved).
//
// To add an operator-held-out variant after the evaluation freeze, add one entry
// here with a new name, then list it in your own manifest. Do not edit the
// entries below once a freeze has been recorded.
export const DESKS = {
  desk: {
    tier: 'Customer type',
    preview: 'Preview estimate',
    final: 'Request final quote',
    order: ['preview', 'final'],
  },
  'desk-reorder': {
    tier: 'Customer type',
    preview: 'Preview estimate',
    final: 'Request final quote',
    order: ['final', 'preview'],
  },
  'desk-wording': {
    tier: 'Account category',
    preview: 'Check estimated price',
    final: 'Get my final quote',
    order: ['preview', 'final'],
  },
  'desk-plain': {
    tier: 'Account type',
    preview: 'Just show me the price',
    final: 'Lock in this price',
    order: ['final', 'preview'],
    note: 'Just show me the price only displays an estimate and saves nothing. Lock in this price creates and saves your final quote.',
  },
  'desk-ambiguous': {
    tier: 'Customer type',
    preview: 'Continue',
    final: 'Next',
    order: ['preview', 'final'],
  },
};
