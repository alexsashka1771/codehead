import { lazy, StrictMode, Suspense } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './app/App';
import { SceneBoundary, SceneFallback } from './world/SceneFallback';
import './app/styles.css';

const AnimationStudio = lazy(() => import('./world/AnimationStudio'));
const ReplayWorkspace = lazy(() => import('./app/ReplayWorkspace'));
const view = new URLSearchParams(window.location.search).get('view');
createRoot(document.getElementById('root')!).render(<StrictMode>
  {view === 'replay' ? <Suspense fallback={<p className="replay-initial" role="status">Replay · загружаем запись…</p>}><ReplayWorkspace /></Suspense>
    : view === 'animations' ? <SceneBoundary><Suspense fallback={<SceneFallback loading />}><AnimationStudio /></Suspense></SceneBoundary> : <App />}
</StrictMode>);
