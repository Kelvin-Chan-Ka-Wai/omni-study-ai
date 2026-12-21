import React, { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import { ClipboardPaste, Upload, Image as ImageIcon } from 'lucide-react';
import { AssessmentQuestion } from '../../types/assessment';
import { BACKEND_URL, OmniStudyAPI, requestError } from '../../services/api';

interface Props {
  index: number;
  sessionId: number;
  question: AssessmentQuestion;
  typedAnswer: string;
  onChangeTyped: (val: string) => void;
  onImageAttached: (serverPath: string, previewUrl: string) => void;
  isSubmitted: boolean;
}

export const PasteSolutionBox: React.FC<Props> = ({
  index,
  sessionId,
  question,
  typedAnswer,
  onChangeTyped,
  onImageAttached,
  isSubmitted,
}) => {
  const [transcribing, setTranscribing] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  const [previewUrl, setPreviewUrl] = useState<string | null>(question.preview_url ? `${BACKEND_URL}${question.preview_url}` : question.handwritten_image_path ? `${BACKEND_URL}/storage/handwritten_snaps/${question.handwritten_image_path.split('/').pop()}` : null);

  const transcribe = async () => {
    setTranscribing(true);
    setErrorMsg('');
    try {
      const result = await OmniStudyAPI.transcribeImage(sessionId, question.id);
      const nextText = (result.transcription || '').trim();
      if (nextText) {
        onChangeTyped(typedAnswer.trim() ? `${typedAnswer.trimEnd()}\n\n${nextText}` : nextText);
      }
    } catch (error) {
      setErrorMsg(requestError(error, 'Could not read handwriting. Please retry.'));
    } finally {
      setTranscribing(false);
    }
  };

  const handlePaste = async (e: React.ClipboardEvent<HTMLDivElement>) => {
    if (isSubmitted) return;
    const items = e.clipboardData?.items;
    if (!items) return;

    for (const item of Array.from(items)) {
      if (item.type.startsWith('image/')) {
        e.preventDefault();
        const blob = item.getAsFile();
        if (!blob) continue;

        setErrorMsg('');
        setUploading(true);
        const reader = new FileReader();
        reader.onerror = () => {
          setUploading(false);
          setErrorMsg('Could not read the pasted image. Try attaching the file instead.');
        };
        reader.onload = async () => {
          try {
            const b64 = reader.result as string;
            const res = await OmniStudyAPI.pasteClipboardImage(sessionId, question.id, b64);
            const fullPreview = `${BACKEND_URL}${res.preview_url}`;
            setPreviewUrl(fullPreview);
            onImageAttached(res.handwritten_image_path, fullPreview);
          } catch (error) {
            setErrorMsg(requestError(error, 'Could not upload pasted image. Please retry.'));
          } finally {
            setUploading(false);
          }
        };
        reader.readAsDataURL(blob);
        break;
      }
    }
  };

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.currentTarget.value = '';
    if (!file) return;
    setErrorMsg('');
    setUploading(true);
    try {
      const res = await OmniStudyAPI.uploadSolutionImageFile(sessionId, question.id, file);
      const fullPreview = `${BACKEND_URL}${res.preview_url}`;
      setPreviewUrl(fullPreview);
      onImageAttached(res.handwritten_image_path, fullPreview);
    } catch (error) {
      setErrorMsg(requestError(error, 'Could not upload image. Please retry.'));
    } finally {
      setUploading(false);
    }
  };

  return (
    <div
      onPaste={handlePaste}
      className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 space-y-4 focus-within:border-indigo-500/60 transition"
    >
      <div className="flex items-start justify-between gap-4">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="rounded-md bg-slate-800 px-2.5 py-1 text-xs font-bold text-indigo-400">
            Q{index} • {question.max_points} pts
          </span>
          <span className="rounded-md bg-emerald-500/15 px-2.5 py-1 text-xs font-medium text-emerald-300 border border-emerald-500/30 uppercase">
            {question.question_type.replace('_', ' ')} (AI Vision Step-by-Step Rubric)
          </span>
          <span className="text-xs text-slate-400">
            [{question.slide_reference} • {question.core_concept_tag}]
            {question.testbank_reference && <span className="ml-2 text-teal-300">{question.testbank_reference}</span>}
          </span>
        </div>

        {isSubmitted && question.score_awarded !== undefined && (
          <span className="rounded-lg bg-indigo-500/20 border border-indigo-500/40 px-3 py-1 text-xs font-bold text-indigo-200">
            Score: {question.score_awarded} / {question.max_points} pts
          </span>
        )}
      </div>

      <div className="prose prose-invert max-w-none text-sm leading-relaxed">
        <ReactMarkdown remarkPlugins={[remarkMath]} rehypePlugins={[rehypeKatex]}>
          {question.prompt_markdown}
        </ReactMarkdown>
      </div>

      {isSubmitted && <div className="text-xs font-semibold text-slate-300">Your submitted work</div>}
      <textarea
        disabled={isSubmitted}
        value={typedAnswer}
        onChange={(e) => onChangeTyped(e.target.value)}
        placeholder={isSubmitted ? (previewUrl ? "See attached solution below." : "No written answer submitted.") : "Type your solution, or paste a photo into this card."}
        rows={3}
        className="w-full rounded-lg border border-slate-800 bg-slate-950 p-3 text-sm text-slate-100 placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
      />

      {/* Cmd+V Paste & Continuity Camera Dropzone */}
      {!isSubmitted && <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-dashed border-slate-700 bg-slate-950/60 px-4 py-3">
        <div className="flex items-center gap-2.5 text-xs text-slate-300">
          <ClipboardPaste className="h-4 w-4 text-indigo-400" />
          <span>
            Press <kbd className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-indigo-300">Cmd + V</kbd> anywhere in this box to paste a handwritten calculation screenshot
          </span>
        </div>

        {!isSubmitted && (
          <label className="flex cursor-pointer items-center gap-1.5 rounded-lg bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 transition">
            <Upload className="h-3.5 w-3.5 text-indigo-400" />
            <span>{uploading ? 'Uploading...' : 'Attach Photo / Continuity Camera'}</span>
            <input
              type="file"
              accept="image/*"
              onChange={handleFileChange}
              className="hidden"
            />
          </label>
        )}
      </div>}

      {errorMsg && <p role="alert" className="text-xs text-rose-300">{errorMsg}</p>}
      {previewUrl && !isSubmitted && <div className="text-xs text-indigo-200 space-y-2"><button type="button" disabled={transcribing} className="underline" onClick={transcribe}>{transcribing ? 'Reading handwriting…' : 'Read handwriting into editable answer'}</button><p>Check the extracted text above before submitting. Your typed answer is used as the verified transcription.</p></div>}
      {previewUrl && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-xs font-medium text-emerald-400">
            <ImageIcon className="h-3.5 w-3.5" />
            <span>Attached handwritten solution:</span>
          </div>
          <img
            src={previewUrl}
            alt="Handwritten Solution Preview"
            className="max-h-64 rounded-lg border border-slate-700 object-contain bg-white p-1"
          />
        </div>
      )}

      {isSubmitted && question.grading_pending && <p className="text-amber-300 text-sm">Written feedback pending.</p>}
      {isSubmitted && question.correct_answer && <div className="prose rounded-lg bg-slate-950 p-3 text-sm"><strong className="text-indigo-300">Reference answer</strong><ReactMarkdown remarkPlugins={[remarkMath]} rehypePlugins={[rehypeKatex]}>{question.correct_answer}</ReactMarkdown></div>}
      {isSubmitted && question.ai_feedback_and_solution && (
        <div className="mt-4 rounded-lg border border-slate-700/80 bg-slate-950/90 p-4 text-xs space-y-2">
          <div className="font-semibold text-indigo-300">Your answer analysis</div>
          <div className="prose assessment-feedback text-xs text-slate-300">
            <ReactMarkdown remarkPlugins={[remarkMath]} rehypePlugins={[rehypeKatex]}>
              {question.ai_feedback_and_solution}
            </ReactMarkdown>
          </div>
        </div>
      )}
    </div>
  );
};
