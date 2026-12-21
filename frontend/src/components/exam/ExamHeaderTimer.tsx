import React, { useEffect, useRef, useState } from 'react';
import { ActiveExamSession } from '../../types/assessment';
import { OmniStudyAPI } from '../../services/api';
interface Props { session: ActiveExamSession; isSubmitted: boolean; onSessionChange: (s: ActiveExamSession) => void; onTimeUpdate: (n: number) => void; onAutoSubmit: () => void; onBeforeGrace: () => Promise<unknown>; }
export function ExamHeaderTimer({ session, isSubmitted, onSessionChange, onTimeUpdate, onAutoSubmit, onBeforeGrace }: Props) {
  const [now, setNow] = useState(Date.now());
  const [busy, setBusy] = useState(false);
  const submitRef = useRef(onAutoSubmit); submitRef.current = onAutoSubmit;
  const fired = useRef(false);
  useEffect(() => { fired.current = false; }, [session.session_id]);
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer); }, []);
  const parsedDeadline = session.deadline_at ? new Date(session.deadline_at).getTime() : NaN;
  const hasValidDeadline = Number.isFinite(parsedDeadline) && parsedDeadline > 0;
  const parsedGraceStart = session.grace_started_at ? new Date(session.grace_started_at).getTime() : NaN;
  const graceStart = Number.isFinite(parsedGraceStart) ? parsedGraceStart : parsedDeadline;
  const grace = session.status === 'grace_upload' || (hasValidDeadline && !session.is_paused && now >= parsedDeadline);
  const remaining = session.is_paused
    ? (session.paused_remaining || 0)
    : hasValidDeadline
    ? Math.max(0, ((grace ? graceStart + session.grace_period_minutes * 60000 : parsedDeadline) - now) / 1000)
    : 0;
  useEffect(() => {
    if (isSubmitted || session.is_paused || !hasValidDeadline) return;
    onTimeUpdate(Math.floor(Math.min(session.time_limit_minutes * 60, Math.max(0, session.time_limit_minutes * 60 - (parsedDeadline - now) / 1000))));
    if (grace && remaining <= 0 && !fired.current) { fired.current = true; submitRef.current(); }
  }, [now, isSubmitted, session.is_paused, hasValidDeadline]);
  const control = async (pause: boolean, enterGrace = false) => { setBusy(true); try { if (enterGrace) await onBeforeGrace(); onSessionChange(await OmniStudyAPI.controlTimer(session.session_id, pause, enterGrace)); } finally { setBusy(false); } };
  return <div className="sticky top-0 z-20 flex flex-wrap justify-between gap-3 rounded-xl bg-slate-900 p-4 border border-slate-700">
    <div><strong>{session.mode.replace(/_/g,' ')}</strong> · {isSubmitted ? 'Completed' : session.is_paused ? 'Paused (practice)' : grace ? 'Photo upload window' : 'Writing time'} {!isSubmitted && <span className="font-mono text-emerald-300">{hasValidDeadline || session.is_paused ? `${Math.floor(remaining / 60)}:${String(Math.floor(remaining % 60)).padStart(2,'0')}` : '--:--'}</span>}</div>
    {!isSubmitted && <div className="flex gap-3"><button disabled={busy || grace} onClick={() => control(!session.is_paused)}>{session.is_paused ? 'Resume' : 'Pause practice'}</button><button disabled={busy || grace} onClick={() => control(false,true)}>Finish writing for optional photo upload</button></div>}
  </div>;
}
