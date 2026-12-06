'use client';

import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { Document, DocumentType } from '@/types';
import { useApi } from '@/lib/api';
import { toVendorDocument } from '@/lib/vendorDocuments';
import { DocumentList } from '@/components/vendors/DocumentList';

const DOCUMENT_FILTERS: Array<{ value: 'all' | DocumentType; label: string }> = [
  { value: 'all', label: 'All files' },
  { value: 'contract', label: 'Contracts' },
  { value: 'invoice', label: 'Invoices' },
  { value: 'purchase_order', label: 'Purchase orders' },
  { value: 'amendment', label: 'Amendments' },
  { value: 'vendor_policy', label: 'Policies' },
  { value: 'other', label: 'Other' },
];

export default function VendorDocumentsPage() {
  const params = useParams();
  const router = useRouter();
  const vendorId = params.id as string;
  const api = useApi();
  const [showUpload, setShowUpload] = useState(false);
  const [documents, setDocuments] = useState<Document[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [documentFilter, setDocumentFilter] = useState<'all' | DocumentType>('all');
  const [refreshKey, setRefreshKey] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    api.documents.listByVendor(vendorId)
      .then((rows) => {
        if (!active) return;
        setDocuments(rows.map(toVendorDocument));
        setError(null);
      })
      .catch((caught) => {
        if (!active) return;
        setError(caught instanceof Error ? caught.message : 'Unable to load vendor documents.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [api, vendorId, refreshKey]);

  const closeUpload = useCallback(() => {
    setShowUpload(false);
    setRefreshKey((key) => key + 1);
  }, []);
  const visibleDocuments = documentFilter === 'all'
    ? documents
    : documents.filter((document) => document.documentType === documentFilter);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '12px' }}>
        <h2 style={{ fontSize: '20px', fontWeight: 700, color: 'var(--text-primary)' }}>
          Documents ({documents.length})
        </h2>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' }}>
          <Link
            href={`/documents?vendor=${encodeURIComponent(vendorId)}`}
            style={{ display: 'inline-flex', alignItems: 'center', gap: '8px', padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--bg-surface-tint)', color: 'var(--color-brand)', border: '1px solid var(--border-tint)', fontSize: '13px', fontWeight: 600, textDecoration: 'none' }}
          >
            Open in Document Explorer
          </Link>
          <button
            type="button"
            onClick={() => setShowUpload(true)}
            style={{ display: 'inline-flex', alignItems: 'center', gap: '8px', padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--color-brand)', color: '#FFFFFF', fontSize: '13px', fontWeight: 600 }}
            onMouseEnter={(e) => (e.currentTarget.style.backgroundColor = 'var(--color-brand-hover)')}
            onMouseLeave={(e) => (e.currentTarget.style.backgroundColor = 'var(--color-brand)')}
          >
            Upload Document
          </button>
        </div>
      </div>

      <div role="tablist" aria-label="Filter documents by type" style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
        {DOCUMENT_FILTERS.map((filter) => {
          const selected = documentFilter === filter.value;
          const count = filter.value === 'all'
            ? documents.length
            : documents.filter((document) => document.documentType === filter.value).length;
          return (
            <button
              key={filter.value}
              type="button"
              role="tab"
              aria-selected={selected}
              onClick={() => setDocumentFilter(filter.value)}
              style={{ padding: '8px 12px', borderRadius: 'var(--radius-full)', border: `1px solid ${selected ? 'var(--color-brand)' : 'var(--border-subtle)'}`, background: selected ? 'var(--color-brand-subtle)' : 'var(--bg-surface)', color: selected ? 'var(--color-brand)' : 'var(--text-secondary)', fontSize: 12, fontWeight: 600, cursor: 'pointer' }}
            >
              {filter.label} ({count})
            </button>
          );
        })}
      </div>

      {error && (
        <div role="alert" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, padding: '12px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'rgba(239, 68, 68, 0.1)', color: 'var(--color-danger)' }}>
          <span>{error}</span>
          <button type="button" onClick={() => setRefreshKey((key) => key + 1)}>Retry</button>
        </div>
      )}
      <DocumentList
        documents={visibleDocuments}
        isLoading={loading}
        onView={(document) => router.push(`/documents/${document.id}`)}
      />

      {showUpload && (
        <div style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(50, 4, 13, 0.65)', backdropFilter: 'blur(3px)', zIndex: 100, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '24px' }}>
          <div style={{ width: '100%', maxWidth: '560px', backgroundColor: '#FFFFFF', borderRadius: 'var(--radius-lg)', boxShadow: 'var(--shadow-lg)', overflow: 'hidden' }}>
            <div style={{ padding: '20px 24px', borderBottom: '1px solid var(--border-subtle)', display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
              <h3 style={{ fontSize: '18px', fontWeight: 700, color: 'var(--text-primary)' }}>Upload Document</h3>
              <button type="button" onClick={closeUpload} aria-label="Close upload dialog">×</button>
            </div>
            <div style={{ padding: '24px' }}>
              <UploadModal vendorId={vendorId} onClose={closeUpload} />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function UploadModal({ vendorId, onClose }: { vendorId: string; onClose: () => void }) {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      if (!['application/pdf', 'image/tiff', 'image/tif'].includes(file.type)) {
        setError('Only PDF and TIFF files are allowed');
        return;
      }
      if (file.size > 50 * 1024 * 1024) {
        setError('File size must be less than 50MB');
        return;
      }
      setSelectedFile(file);
      setError(null);
    }
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    const file = e.dataTransfer.files[0];
    if (file) {
      const mockEvent = { target: { files: [file] } } as unknown as React.ChangeEvent<HTMLInputElement>;
      handleFileSelect(mockEvent);
    }
  };

  const handleUpload = async () => {
    if (!selectedFile) return;
    setIsUploading(true);
    setProgress(0);
    setError(null);

    try {
      const formData = new FormData();
      formData.append('file', selectedFile);
      // The legacy upload endpoint expects a type field; "other" is a neutral
      // placeholder while the classification pipeline determines the type.
      formData.append('documentType', 'other');
      formData.append('vendorId', vendorId);

      const response = await fetch('/api/documents/upload', {
        method: 'POST',
        body: formData,
      });

      if (!response.ok) throw new Error('Upload failed');

      // Simulate progress
      const interval = setInterval(() => {
        setProgress(p => Math.min(p + 10, 90));
      }, 200);

      setTimeout(() => {
        clearInterval(interval);
        setProgress(100);
        setIsUploading(false);
        onClose();
      }, 1000);
    } catch (err) {
      setIsUploading(false);
      setError(err instanceof Error ? err.message : 'Upload failed');
    }
  };

  return (
    <div>
      <div
        onDragOver={handleDragOver}
        onDrop={handleDrop}
        style={{
          border: selectedFile ? '2px solid var(--color-success)' : '2px dashed var(--border-subtle)',
          borderRadius: 'var(--radius-lg)',
          padding: '40px 24px',
          textAlign: 'center',
          backgroundColor: selectedFile ? 'var(--color-success-subtle)' : 'var(--bg-app)',
          transition: 'all var(--transition-fast)',
        }}
      >
        <input
          type="file"
          id="file-upload"
          accept=".pdf,.tiff,.tif"
          onChange={handleFileSelect}
          style={{ display: 'none' }}
        />
        {selectedFile ? (
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '12px', padding: '16px', backgroundColor: '#FFFFFF', borderRadius: 'var(--radius-md)', border: '1px solid var(--border-subtle)' }}>
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="var(--color-success)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
              <polyline points="14 2 14 8 20 8" />
            </svg>
            <div style={{ textAlign: 'left' }}>
              <div style={{ fontWeight: 600, color: 'var(--text-primary)' }}>{selectedFile.name}</div>
              <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{(selectedFile.size / 1024 / 1024).toFixed(2)} MB</div>
            </div>
            <button onClick={() => setSelectedFile(null)} style={{ padding: '4px', color: 'var(--text-muted)' }} onMouseEnter={(e) => e.currentTarget.style.color = 'var(--color-danger)'}>
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
            </button>
          </div>
        ) : (
          <div>
            <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="var(--text-muted)" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" style={{ marginBottom: '12px' }}>
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
              <polyline points="17 8 12 3 7 8" />
              <line x1="12" y1="3" x2="12" y2="15" />
            </svg>
            <p style={{ fontSize: '15px', fontWeight: 600, color: 'var(--text-primary)', marginBottom: '4px' }}>Drag & drop a file here, or click to browse</p>
            <p style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Supports PDF, TIFF (max 50MB)</p>
            <button onClick={() => document.getElementById('file-upload')?.click()} style={{ marginTop: '16px', padding: '10px 20px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--color-brand)', color: '#FFFFFF', fontSize: '13px', fontWeight: 600 }}>
              Choose File
            </button>
          </div>
        )}
      </div>

      {error && (
        <div style={{ marginTop: '16px', padding: '12px', backgroundColor: 'var(--color-danger-subtle)', border: '1px solid var(--color-danger-border)', borderRadius: 'var(--radius-md)', color: 'var(--color-danger)', fontSize: '13px' }}>
          {error}
        </div>
      )}

      {isUploading && (
        <div style={{ marginTop: '20px' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
            <span style={{ fontSize: '13px', fontWeight: 600, color: 'var(--text-secondary)' }}>Uploading...</span>
            <span style={{ fontSize: '13px', fontWeight: 600, color: 'var(--color-brand)' }}>{progress}%</span>
          </div>
          <div style={{ height: '6px', backgroundColor: 'var(--border-subtle)', borderRadius: 'var(--radius-full)', overflow: 'hidden' }}>
            <div style={{ width: `${progress}%`, height: '100%', backgroundColor: 'var(--color-brand)', borderRadius: 'var(--radius-full)', transition: 'width var(--transition-fast)' }} />
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: '12px', justifyContent: 'flex-end', marginTop: '24px', paddingTop: '16px', borderTop: '1px solid var(--border-subtle)' }}>
        <button onClick={onClose} disabled={isUploading} style={{ padding: '10px 20px', borderRadius: 'var(--radius-md)', fontSize: '13px', fontWeight: 600, color: 'var(--text-secondary)', backgroundColor: 'var(--bg-app)', border: '1px solid var(--border-subtle)' }}>
          Cancel
        </button>
        <button
          onClick={handleUpload}
          disabled={!selectedFile || isUploading}
          style={{
            padding: '10px 20px',
            borderRadius: 'var(--radius-md)',
            fontSize: '13px',
            fontWeight: 600,
            color: '#FFFFFF',
            backgroundColor: selectedFile && !isUploading ? 'var(--color-brand)' : 'var(--border-subtle)',
          }}
        >
          {isUploading ? 'Uploading...' : 'Upload Document'}
        </button>
      </div>
    </div>
  );
}
