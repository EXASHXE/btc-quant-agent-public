import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './tokens.css';
import './signature.css';
import './totk-light.css';
import './totk-polish.css';
import './totk-night.css';
import './app-shell-patch.css';
import { R42App } from './R42App';

import { restore } from './session';

const rootEl = document.getElementById('r42-root');
if (rootEl) void restore().then(session => {
  createRoot(rootEl).render(
    <StrictMode>
      <R42App initialBase={session?.url} initialStorage={session?.credentials}/>
    </StrictMode>
  );
});
