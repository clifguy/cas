import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '../client';
import * as client from '../client';
import {
  sourceTypeForFilename,
  uploadBatchIngest,
  detectIngestProfile,
  inPlainWords,
  PROFILE_PROBE_PATH,
} from '../ingest';
import type { BatchIngestEvent, BatchIngestUploadMetadata } from '../types';

vi.mock('../client', async () => {
  const actual = await vi.importActual<typeof import('../client')>('../client');
  return {
    ...actual,
    apiUploadStream: vi.fn(),
    readSSEStream: vi.fn(),
    apiPost: vi.fn(),
  };
});

const apiUploadStreamMock = vi.mocked(client.apiUploadStream);
const readSSEStreamMock = vi.mocked(client.readSSEStream);
const apiPostMock = vi.mocked(client.apiPost);

// ---------------------------------------------------------------------------
// A. Source-type derivation
// ---------------------------------------------------------------------------

describe('sourceTypeForFilename', () => {
  it('A1: maps known extensions (case-insensitive) to SAGE source types', () => {
    expect(sourceTypeForFilename('notes.md')).toBe('markdown');
    expect(sourceTypeForFilename('notes.markdown')).toBe('markdown');
    expect(sourceTypeForFilename('Brief.DOCX')).toBe('docx');
    expect(sourceTypeForFilename('sheet.xlsx')).toBe('xlsx');
    expect(sourceTypeForFilename('Deck.PPTX')).toBe('pptx');
    expect(sourceTypeForFilename('scan.PDF')).toBe('pdf');
    expect(sourceTypeForFilename('letterhead.dotx')).toBe('docx');
    expect(sourceTypeForFilename('Theme.POTX')).toBe('pptx');
  });

  it('A3: maps data-file extensions to the structured_data source type', () => {
    expect(sourceTypeForFilename('ledger.json')).toBe('structured_data');
    expect(sourceTypeForFilename('events.JSONL')).toBe('structured_data');
    expect(sourceTypeForFilename('config.yaml')).toBe('structured_data');
    expect(sourceTypeForFilename('config.yml')).toBe('structured_data');
    expect(sourceTypeForFilename('pyproject.toml')).toBe('structured_data');
    expect(sourceTypeForFilename('scan.XML')).toBe('structured_data');
    expect(sourceTypeForFilename('table.csv')).toBe('structured_data');
    expect(sourceTypeForFilename('table.TSV')).toBe('structured_data');
  });

  it('A4: maps still-image extensions to the image source type', () => {
    expect(sourceTypeForFilename('shot.png')).toBe('image');
    expect(sourceTypeForFilename('photo.JPG')).toBe('image');
    expect(sourceTypeForFilename('photo.jpeg')).toBe('image');
    expect(sourceTypeForFilename('anim.gif')).toBe('image');
    expect(sourceTypeForFilename('pic.webp')).toBe('image');
    expect(sourceTypeForFilename('IMG_0001.HEIC')).toBe('image');
    expect(sourceTypeForFilename('pic.heif')).toBe('image');
    expect(sourceTypeForFilename('scan.tif')).toBe('image');
    expect(sourceTypeForFilename('scan.TIFF')).toBe('image');
  });

  it('A5: maps recording extensions to the audio and video source types', () => {
    for (const name of ['a.mp3', 'a.M4A', 'a.wav', 'a.flac', 'a.ogg', 'a.oga', 'a.opus']) {
      expect(sourceTypeForFilename(name)).toBe('audio');
    }
    for (const name of ['v.mp4', 'v.m4v', 'IMG_0002.MOV', 'v.webm', 'v.mkv']) {
      expect(sourceTypeForFilename(name)).toBe('video');
    }
  });

  it('A2: returns null for unknown or extension-less names', () => {
    expect(sourceTypeForFilename('notes.txt')).toBeNull();
    expect(sourceTypeForFilename('README')).toBeNull();
    expect(sourceTypeForFilename('archive.tar.gz')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// B. Multipart upload client
// ---------------------------------------------------------------------------

describe('uploadBatchIngest', () => {
  beforeEach(() => {
    apiUploadStreamMock.mockReset();
    readSSEStreamMock.mockReset();
  });

  it('B1: posts multipart to documents:batch with a position-aligned metadata envelope', async () => {
    apiUploadStreamMock.mockResolvedValue({} as ReadableStream<Uint8Array>);
    readSSEStreamMock.mockResolvedValue();

    const items = [
      { file: new File(['a'], 'a.md'), source_type: 'markdown' },
      { file: new File(['b'], 'b.pdf'), source_type: 'pdf' },
    ];
    await uploadBatchIngest('v1', items, vi.fn(), undefined, { inferEdges: true, needsReview: false });

    expect(apiUploadStreamMock).toHaveBeenCalledTimes(1);
    const [path, form] = apiUploadStreamMock.mock.calls[0] as [string, FormData];
    expect(path).toBe('/sage_vaults/v1/documents:batch');

    const fileParts = form.getAll('files') as File[];
    expect(fileParts.map(f => f.name)).toEqual(['a.md', 'b.pdf']);

    const metadata = JSON.parse(form.get('metadata') as string) as BatchIngestUploadMetadata;
    expect(metadata.infer_edges).toBe(true);
    expect(metadata.needs_review).toBe(false);
    expect(metadata.files.map(f => f.source_type)).toEqual(['markdown', 'pdf']);
  });

  it('B1b: threads dryRun into the envelope, and defaults it off', async () => {
    // The option exists so a caller can ask what the batch would do without
    // persisting it. A type that declares the field while the only builder
    // cannot set it would describe nothing reachable, so both arms are pinned
    // here: an explicit true must survive into the envelope, and the default
    // must be a real run rather than an absent key the server has to guess at.
    apiUploadStreamMock.mockResolvedValue({} as ReadableStream<Uint8Array>);
    readSSEStreamMock.mockResolvedValue();

    const items = [{ file: new File(['a'], 'a.md'), source_type: 'markdown' }];

    await uploadBatchIngest('v1', items, vi.fn(), undefined, { dryRun: true });
    const [, dryForm] = apiUploadStreamMock.mock.calls[0] as [string, FormData];
    const dryMetadata = JSON.parse(dryForm.get('metadata') as string) as BatchIngestUploadMetadata;
    expect(dryMetadata.dry_run).toBe(true);

    await uploadBatchIngest('v1', items, vi.fn());
    const [, realForm] = apiUploadStreamMock.mock.calls[1] as [string, FormData];
    const realMetadata = JSON.parse(
      realForm.get('metadata') as string,
    ) as BatchIngestUploadMetadata;
    expect(realMetadata.dry_run).toBe(false);
  });

  it('B2: metadata.files order matches the appended file parts order (alignment guard)', async () => {
    apiUploadStreamMock.mockResolvedValue({} as ReadableStream<Uint8Array>);
    readSSEStreamMock.mockResolvedValue();

    // Three distinct source types in a deliberate order. A mis-aligned or
    // re-sorted mapping would surface here even though the counts match.
    const items = [
      { file: new File(['1'], 'first.docx'), source_type: 'docx' },
      { file: new File(['2'], 'second.md'), source_type: 'markdown' },
      { file: new File(['3'], 'third.xlsx'), source_type: 'xlsx' },
    ];
    await uploadBatchIngest('v1', items, vi.fn());

    const [, form] = apiUploadStreamMock.mock.calls[0] as [string, FormData];
    const partNames = (form.getAll('files') as File[]).map(f => f.name);
    const metadata = JSON.parse(form.get('metadata') as string) as BatchIngestUploadMetadata;

    expect(partNames).toEqual(['first.docx', 'second.md', 'third.xlsx']);
    expect(metadata.files.map(f => f.source_type)).toEqual(['docx', 'markdown', 'xlsx']);
  });

  it('B2b: defaults infer_edges=false and needs_review=true when opts omitted', async () => {
    apiUploadStreamMock.mockResolvedValue({} as ReadableStream<Uint8Array>);
    readSSEStreamMock.mockResolvedValue();

    await uploadBatchIngest('v1', [{ file: new File(['a'], 'a.md'), source_type: 'markdown' }], vi.fn());

    const [, form] = apiUploadStreamMock.mock.calls[0] as [string, FormData];
    const metadata = JSON.parse(form.get('metadata') as string) as BatchIngestUploadMetadata;
    expect(metadata.infer_edges).toBe(false);
    expect(metadata.needs_review).toBe(true);
  });

  it('B3: forwards each parsed SSE event to onEvent in stream order', async () => {
    const events: BatchIngestEvent[] = [
      { event_type: 'progress', file_index: 0, total_files: 1, filename: 'a.md', stage: 'projection', status: 'started' },
      { event_type: 'progress', file_index: 0, total_files: 1, filename: 'a.md', stage: 'projection', status: 'completed', document_id: 'd1' },
      {
        event_type: 'summary',
        documents_created: { new: 1, new_version: 0 },
        metadata_pending: 1,
        edges_created: {},
        edges_staged: {},
        edges_removed: 0,
        edges_dropped: 0,
        abstracts_generated: 1,
        abstracts_deferred: 0,
        error_count: 0,
        errors: [],
      },
    ];

    apiUploadStreamMock.mockResolvedValue({} as ReadableStream<Uint8Array>);
    readSSEStreamMock.mockImplementation(async (_stream, onEvent) => {
      for (const event of events) {
        onEvent(event as unknown as Record<string, unknown>);
      }
    });

    const onEvent = vi.fn();
    await uploadBatchIngest('v1', [{ file: new File(['a'], 'a.md'), source_type: 'markdown' }], onEvent);

    expect(onEvent).toHaveBeenCalledTimes(3);
    expect(onEvent.mock.calls[0][0]).toEqual(events[0]);
    expect(onEvent.mock.calls[2][0]).toEqual(events[2]);
    expect((onEvent.mock.calls[2][0] as BatchIngestEvent).event_type).toBe('summary');
  });

  it('B4: surfaces a pre-stream ApiError without opening the stream', async () => {
    const err = new ApiError('invalid_batch_metadata', 'files length does not match');
    apiUploadStreamMock.mockRejectedValue(err);

    const onEvent = vi.fn();
    await expect(
      uploadBatchIngest('v1', [{ file: new File(['a'], 'a.md'), source_type: 'markdown' }], onEvent),
    ).rejects.toBe(err);

    expect(onEvent).not.toHaveBeenCalled();
    expect(readSSEStreamMock).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// D. Profile detection
// ---------------------------------------------------------------------------

describe('detectIngestProfile', () => {
  beforeEach(() => {
    apiPostMock.mockReset();
    window.history.replaceState({}, '', '/ingest');
  });
  afterEach(() => {
    window.history.replaceState({}, '', '/ingest');
  });

  it('D1: probe local_profile_only resolves to hosted', async () => {
    apiPostMock.mockRejectedValue(new ApiError('local_profile_only', 'co-located capability', { status: 501 }));
    expect(await detectIngestProfile('v1')).toBe('hosted');
  });

  it('D2: any non-501 outcome resolves to co-located', async () => {
    apiPostMock.mockRejectedValue(new ApiError('invalid_directory', 'no such directory'));
    expect(await detectIngestProfile('v1')).toBe('co-located');

    apiPostMock.mockReset();
    apiPostMock.mockResolvedValue({ files: [], warnings: [] } as never);
    expect(await detectIngestProfile('v1')).toBe('co-located');
  });

  it('D3: probes the non-existent sentinel path, never a real one', async () => {
    apiPostMock.mockRejectedValue(new ApiError('invalid_directory', 'no such directory'));
    await detectIngestProfile('v1');

    const [path, body] = apiPostMock.mock.calls[0] as [string, { directory: string }];
    expect(path).toBe('/app/scan');
    expect(body.directory).toBe(PROFILE_PROBE_PATH);
    expect(body.directory).not.toBe('');
    expect(body.directory).not.toBe('/');
  });

  it('D4: a ?profile= URL override wins without probing', async () => {
    window.history.replaceState({}, '', '/ingest?profile=hosted');
    expect(await detectIngestProfile('v1')).toBe('hosted');
    expect(apiPostMock).not.toHaveBeenCalled();

    window.history.replaceState({}, '', '/ingest?profile=colocated');
    expect(await detectIngestProfile('v1')).toBe('co-located');
    expect(apiPostMock).not.toHaveBeenCalled();
  });

  it('D5: an auth_required probe rethrows, resolving to neither profile', async () => {
    // A lapsed session answers the probe with auth_required, which says
    // nothing about the deployment profile; resolving it to co-located would
    // render the directory scan on the hosted profile.
    const refusal = new ApiError('auth_required', 'A signed-in session is required.');
    apiPostMock.mockRejectedValue(refusal);
    await expect(detectIngestProfile('v1')).rejects.toBe(refusal);
  });
});

// ---------------------------------------------------------------------------
// E. Refusals in the page's words
// ---------------------------------------------------------------------------

describe('inPlainWords', () => {
  it('E1: rewords a paused upload and keeps its code', () => {
    const reworded = inPlainWords(new ApiError('request_body_timeout', 'raw', null)) as ApiError;
    expect(reworded).toBeInstanceOf(ApiError);
    expect(reworded.code).toBe('request_body_timeout');
    expect(reworded.message).toMatch(/paused for 30 seconds.*send the files again/);
  });

  it('E2: leaves every other error as it is', () => {
    for (const err of [new ApiError('sage_upstream_timeout', 'raw', null), new Error('raw')]) {
      expect(inPlainWords(err)).toBe(err);
    }
  });
});
