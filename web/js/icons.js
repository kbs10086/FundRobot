const paths = {
  dashboard:
    '<rect x="3" y="3" width="7" height="7" rx="1.6"/><rect x="14" y="3" width="7" height="7" rx="1.6"/><rect x="3" y="14" width="7" height="7" rx="1.6"/><rect x="14" y="14" width="7" height="7" rx="1.6"/>',
  research:
    '<circle cx="10.8" cy="10.8" r="6.8"/><path d="m20 20-3.8-3.8"/><path d="m7.8 12.8 2-2 2 1.4 3-3"/>',
  advice:
    '<path d="M12 2.8 13.8 8l5 1.8-5 1.8L12 17l-1.8-5.4-5-1.8 5-1.8L12 2.8Z"/><path d="m19 15 .7 2.1 2 .8-2 .8L19 21l-.7-2.3-2-.8 2-.8L19 15Z"/>',
  versions:
    '<path d="m12 3 9 4.8-9 4.8-9-4.8L12 3Z"/><path d="m3 12.2 9 4.8 9-4.8"/><path d="m3 16.4 9 4.8 9-4.8"/>',
  monitor: '<path d="M3 12h4l2.5-6 4.2 12 2.4-6H21"/>',
  reports:
    '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/><path d="M9 12h6M9 16h6"/>',
  audits:
    '<path d="M12 3 4.5 6v5.7c0 4.4 3.2 7.4 7.5 8.8 4.3-1.4 7.5-4.4 7.5-8.8V6L12 3Z"/><path d="m8.5 12 2.3 2.3 4.8-4.9"/>',
  runs:
    '<path d="M3.5 12a8.5 8.5 0 1 0 2.8-6.4"/><path d="M3.5 4.5V9h4.5"/><path d="M12 7.5v4.8l3.2 2"/>',
  chevronRight: '<path d="m9 5 7 7-7 7"/>',
  chevronDown: '<path d="m5 9 7 7 7-7"/>',
  chevronLeft: '<path d="m15 5-7 7 7 7"/>',
  arrowRight: '<path d="M4 12h15"/><path d="m13 6 6 6-6 6"/>',
  arrowLeft: '<path d="M20 12H5"/><path d="m11 6-6 6 6 6"/>',
  arrowUpRight: '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  play: '<path d="m8 5 11 7-11 7V5Z"/>',
  copy:
    '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  download: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M4 20h16"/>',
  refresh:
    '<path d="M20 11a8 8 0 0 0-14.5-3.7L4 9"/><path d="M4 4v5h5"/><path d="M4 13a8 8 0 0 0 14.5 3.7L20 15"/><path d="M20 20v-5h-5"/>',
  x: '<path d="m6 6 12 12M18 6 6 18"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  external: '<path d="M14 4h6v6"/><path d="M20 4 10 14"/><path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4"/>',
  check: '<path d="m5 12.5 4.3 4.3L19 6.8"/>',
  alertTriangle:
    '<path d="M12 3.5 2.8 20h18.4L12 3.5Z"/><path d="M12 9v5"/><path d="M12 17.2h.01"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 7.7h.01"/>',
  lock:
    '<rect x="5" y="10" width="14" height="10" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/><path d="M12 14v2.5"/>',
  database:
    '<ellipse cx="12" cy="5.5" rx="7.5" ry="3"/><path d="M4.5 5.5v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-6"/><path d="M4.5 11.5v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-6"/>',
  wallet:
    '<path d="M4 7.5A2.5 2.5 0 0 1 6.5 5H18a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H6.5A2.5 2.5 0 0 1 4 16.5v-9Z"/><path d="M4 8h14"/><path d="M15.5 12.5h3"/>',
  target:
    '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/><circle cx="12" cy="12" r="1"/>',
  scale:
    '<path d="M12 3v18"/><path d="M5 7h14"/><path d="m5 7-2.5 5.5h5L5 7Z"/><path d="m19 7-2.5 5.5h5L19 7Z"/><path d="M8 21h8"/>',
  cpu:
    '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="10" y="10" width="4" height="4"/><path d="M9 2.8V6M15 2.8V6M9 18v3.2M15 18v3.2M2.8 9H6M2.8 15H6M18 9h3.2M18 15h3.2"/>',
  terminal: '<path d="m5 7 5 5-5 5"/><path d="M12 17h7"/>',
  sliders:
    '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  eye:
    '<path d="M2.5 12S6 5.8 12 5.8 21.5 12 21.5 12 18 18.2 12 18.2 2.5 12 2.5 12Z"/><circle cx="12" cy="12" r="3"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.2 2"/>',
  search: '<circle cx="10.8" cy="10.8" r="6.6"/><path d="m20 20-4-4"/>',
  filter: '<path d="M3.5 5h17l-6.5 8v5l-4 2v-7L3.5 5Z"/>',
  file: '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>',
  spark: '<path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M18 6l-2.5 2.5M8.5 15.5 6 18"/>',
  shield: '<path d="M12 3 4.5 6v5.7c0 4.4 3.2 7.4 7.5 8.8 4.3-1.4 7.5-4.4 7.5-8.8V6L12 3Z"/>',
  layers:
    '<path d="m12 3 9 4.8-9 4.8-9-4.8L12 3Z"/><path d="m3 12.2 9 4.8 9-4.8"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2.2"/>',
  trash:
    '<path d="M4 7h16"/><path d="M9.5 7V4.8c0-.4.4-.8.8-.8h3.4c.4 0 .8.4.8.8V7"/><path d="M6.5 7l1 12.2c.1.9.8 1.8 1.8 1.8h5.4c1 0 1.7-.9 1.8-1.8L17.5 7"/><path d="M10 11.5v5.5M14 11.5v5.5"/>',
  maximize:
    '<path d="M15 3h6v6"/><path d="M9 21H3v-6"/><path d="m21 3-7 7"/><path d="m3 21 7-7"/>',
  minimize:
    '<path d="M4 14h6v6"/><path d="M20 10h-6V4"/><path d="m14 10 7-7"/><path d="m3 21 7-7"/>',
  panelLeft:
    '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
  panelRight:
    '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/>',
};

export function icon(name, size = 18, className = "") {
  const body = paths[name] || paths.spark;
  return `<svg class="icon ${className}" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
}

export function logoMark(size = 42) {
  return `<svg class="brand-glyph" width="${size}" height="${size}" viewBox="0 0 48 48" fill="none" aria-hidden="true">
    <rect x="1" y="1" width="46" height="46" rx="14" fill="#c9df79"/>
    <path d="M8 29c4.2-9 9.6-13.5 16-13.5S36 20 40 29" stroke="#10251f" stroke-width="2.6" stroke-linecap="round"/>
    <path d="M12 34c3.2-5.2 7.2-7.8 12-7.8s8.8 2.6 12 7.8" stroke="#10251f" stroke-width="2.2" stroke-linecap="round" opacity=".55"/>
    <circle cx="24" cy="15.5" r="4.2" fill="#10251f"/>
  </svg>`;
}
