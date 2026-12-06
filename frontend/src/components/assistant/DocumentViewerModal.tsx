'use client';

import React, { useEffect } from 'react';
import dynamic from 'next/dynamic';
import Link from 'next/link';

const ProvenancePdfViewer = dynamic(
  () => import('@/components/documents/ProvenancePdfViewer').then((module) => module.ProvenancePdfViewer),
  { ssr: false, loading: () => <p>Loading document preview…</p> },
);

interface DocumentViewerModalProps {
  isOpen: boolean;
  onClose: () => void;
  documentId: string;
  initialPage?: number;
  bbox?: number[] | null;
  documentTitle?: string;
  excerpt?: string | null;
}

/** Show the authenticated original document at the cited page. */
export const DocumentViewerModal: React.FC<DocumentViewerModalProps> = ({
  isOpen, onClose, documentId, initialPage = 1, documentTitle = 'Document', excerpt,
}) => {
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (isOpen && event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose]);

  if (!isOpen) return null;
  return (
    <div role="presentation" onClick={onClose} style={{
      position: 'fixed', inset: 0, background: 'rgba(18,14,24,.65)', zIndex: 9999,
      display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24,
    }}>
      <div role="dialog" aria-modal="true" aria-label={documentTitle}
        onClick={(event) => event.stopPropagation()} style={{
          width: 'min(92vw, 1000px)', maxHeight: '90vh', overflow: 'auto',
          background: 'white', borderRadius: 12, padding: 20,
        }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', gap: 16 }}>
          <strong>{documentTitle}</strong>
          <div style={{ display: 'flex', gap: 16 }}>
            <Link href={`/documents/${documentId}?page=${initialPage}`}>Open document</Link>
            <button type="button" onClick={onClose} aria-label="Close document preview">Close</button>
          </div>
        </div>
        {excerpt && <blockquote>{excerpt}</blockquote>}
        <ProvenancePdfViewer key={`${documentId}:${initialPage}`} documentId={documentId}
          filename={documentTitle} document={null} highlightedField={null}
          highlightedPage={initialPage} onFieldCite={() => {}} />
      </div>
    </div>
  );
};
