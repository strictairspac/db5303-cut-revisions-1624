export const state = {session: JSON.parse(sessionStorage.getItem('demo-session') || 'null'), spec:null,
                      cases:[], runs:[], evidence:[], audit:[], draft:null,
                      shotSearch:{shotId:'', loading:false, data:null, error:''}};

export function setSession(session) {
  state.session = session;
  state.spec = null;
  state.draft = null;
  if (session) sessionStorage.setItem('demo-session', JSON.stringify(session));
  else sessionStorage.removeItem('demo-session');
}
