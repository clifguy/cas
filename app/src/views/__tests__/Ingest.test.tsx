import { render, screen, waitFor, within, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, Outlet } from 'react-router';
import Ingest from '../Ingest';
import * as ingestApi from '../../api/ingest';
import { ApiError } from '../../api/client';
import type { VaultContext } from '../../App';
import type { VaultSummary, BatchIngestEvent } from '../../api/types';

// Mock the ingest API surface but keep sourceTypeForFilename real so the
// view's extension-based source-type derivation (E5) is genuinely exercised.
vi.mock('../../api/ingest', async () => {
  const actual = await vi.importActual<typeof import('../../api/ingest')>('../../api/ingest');
  return {
    ...actual,
    detectIngestProfile: vi.fn(),
    uploadBatchIngest: vi.fn(),
    scanDirectory: vi.fn(),
    startIngestion: vi.fn(),
  };
});

const detectIngestProfileMock = vi.mocked(ingestApi.detectIngestProfile);
const uploadBatchIngestMock = vi.mocked(ingestApi.uploadBatchIngest);

const mockVault: VaultSummary = {
  id: 'example_vault',
  name: 'Example Vault',
  description: 'Test vault',
  document_count: 0,
  doc_types: [],
  lifecycle_states: [],
  adapters: [],
  projects: [],
};

function TestWrapper({ vaultId, vault }: { vaultId: string; vault: VaultSummary | null }) {
  const ctx: VaultContext = { vaultId, vault, vaults: vault ? [vault] : [] };
  return (
    <MemoryRouter initialEntries={['/ingest']}>
      <Routes>
        <Route element={<WrapperWithContext ctx={ctx} />}>
          <Route path="ingest" element={<Ingest />} />
        </Route>
      </Routes>
    </MemoryRouter>
  );
}

function WrapperWithContext({ ctx }: { ctx: VaultContext }) {
  return <Outlet context={ctx} />;
}

beforeEach(() => {
  detectIngestProfileMock.mockReset();
  uploadBatchIngestMock.mockReset();
});

describe('Ingest view — co-located profile', () => {
  beforeEach(() => {
    detectIngestProfileMock.mockResolvedValue('co-located');
  });

  it('renders all three step labels', () => {
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    expect(screen.getByText(/1\. Directory Input/)).toBeInTheDocument();
    expect(screen.getByText(/2\. Scan Preview/)).toBeInTheDocument();
    expect(screen.getByText(/3\. Ingestion/)).toBeInTheDocument();
  });

  it('E1: shows the directory input and Scan button, not the file picker', async () => {
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    expect(await screen.findByPlaceholderText('/path/to/source/directory')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /scan/i })).toBeInTheDocument();
    expect(screen.queryByTestId('upload-file-input')).not.toBeInTheDocument();
  });

  it('shows vault not found for unknown vault', () => {
    render(<TestWrapper vaultId="nonexistent" vault={null} />);
    expect(screen.getByText('Vault not found.')).toBeInTheDocument();
  });
});

describe('Ingest view — profile probe refused for a lapsed session', () => {
  it('E8: renders neither affordance and leaves no unhandled rejection', async () => {
    detectIngestProfileMock.mockRejectedValue(
      new ApiError('auth_required', 'A signed-in session is required.'),
    );
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);

    await waitFor(() => expect(detectIngestProfileMock).toHaveBeenCalled());
    // Let the rejected probe settle before asserting the view held its state.
    await act(async () => {});
    expect(screen.getByText(/Detecting deployment profile/)).toBeInTheDocument();
    expect(screen.queryByPlaceholderText('/path/to/source/directory')).not.toBeInTheDocument();
    expect(screen.queryByTestId('upload-file-input')).not.toBeInTheDocument();
  });
});

describe('Ingest view — profile probe failing for another reason', () => {
  it('E9: logs the failure rather than swallowing it', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const failure = new TypeError('Failed to fetch');
    detectIngestProfileMock.mockRejectedValue(failure);
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);

    await waitFor(() => expect(warn).toHaveBeenCalledWith(expect.stringContaining('[ingest]'), failure));
    expect(screen.getByText(/Detecting deployment profile/)).toBeInTheDocument();
    warn.mockRestore();
  });
});

describe('Ingest view — hosted profile', () => {
  beforeEach(() => {
    detectIngestProfileMock.mockResolvedValue('hosted');
  });

  it('E2: shows the file-upload affordance, not the directory input', async () => {
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    expect(await screen.findByTestId('upload-file-input')).toBeInTheDocument();
    expect(screen.queryByPlaceholderText('/path/to/source/directory')).not.toBeInTheDocument();
  });

  it('E3: selecting files and uploading drives the Step 3 log and summary', async () => {
    const user = userEvent.setup();
    let captured: ((e: BatchIngestEvent) => void) | null = null;
    uploadBatchIngestMock.mockImplementation((_vaultId, _items, onEvent) => {
      captured = onEvent;
      return new Promise<void>(() => {}); // keep the stream open
    });

    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    const input = await screen.findByTestId('upload-file-input');

    await user.upload(input, [
      new File(['one'], 'one.md', { type: 'text/markdown' }),
      new File(['two'], 'two.pdf', { type: 'application/pdf' }),
    ]);

    await user.click(await screen.findByRole('button', { name: /upload selected \(2\)/i }));

    expect(uploadBatchIngestMock).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      captured!({
        event_type: 'progress',
        file_index: 0,
        total_files: 2,
        filename: 'one.md',
        stage: 'projection',
        status: 'completed',
        document_id: 'd1',
      });
    });
    expect(screen.getByText(/\[completed\] one\.md/)).toBeInTheDocument();

    act(() => {
      captured!({
        event_type: 'summary',
        documents_created: { new: 2, new_version: 0 },
        metadata_pending: 2,
        edges_created: {},
        edges_staged: {},
        edges_removed: 0,
        edges_dropped: 0,
        abstracts_generated: 2,
        abstracts_deferred: 0,
        error_count: 0,
        errors: [],
      });
    });
    expect(screen.getByText('Results Summary')).toBeInTheDocument();
    expect(screen.getByText(/2 \(2 new, 0 new version\)/)).toBeInTheDocument();
  });

  it('E4: a failed progress event and a SAGE summary with edges render in the reused UI', async () => {
    const user = userEvent.setup();
    let captured: ((e: BatchIngestEvent) => void) | null = null;
    uploadBatchIngestMock.mockImplementation((_vaultId, _items, onEvent) => {
      captured = onEvent;
      return new Promise<void>(() => {});
    });

    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    const input = await screen.findByTestId('upload-file-input');
    await user.upload(input, [new File(['bad'], 'bad.pdf', { type: 'application/pdf' })]);
    await user.click(await screen.findByRole('button', { name: /upload selected \(1\)/i }));
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      captured!({
        event_type: 'progress',
        file_index: 0,
        total_files: 1,
        filename: 'bad.pdf',
        stage: 'projection',
        status: 'failed',
        error: 'Unsupported PDF',
      });
    });
    expect(screen.getByText(/\[failed\] bad\.pdf/)).toBeInTheDocument();
    expect(screen.getByText(/Unsupported PDF/)).toBeInTheDocument();

    act(() => {
      captured!({
        event_type: 'summary',
        documents_created: { new: 0, new_version: 0 },
        metadata_pending: 0,
        edges_created: { supersedes: 1 },
        edges_staged: {},
        edges_removed: 0,
        edges_dropped: 0,
        abstracts_generated: 0,
        abstracts_deferred: 0,
        error_count: 1,
        errors: [
          { file_index: 1, filename: 'bad.pdf', source_path: 'bad.pdf', message: 'Unsupported PDF' },
        ],
      });
    });
    // The Tier-1 edges row renders the SAGE summary's edges_created map.
    expect(screen.getByText('1 supersedes')).toBeInTheDocument();
  });

  it('E6: edge warnings render next to the drop count with reason and endpoints', async () => {
    const user = userEvent.setup();
    let captured: ((e: BatchIngestEvent) => void) | null = null;
    uploadBatchIngestMock.mockImplementation((_vaultId, _items, onEvent) => {
      captured = onEvent;
      return new Promise<void>(() => {});
    });

    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    const input = await screen.findByTestId('upload-file-input');
    await user.upload(input, [new File(['one'], 'one.md', { type: 'text/markdown' })]);
    await user.click(await screen.findByRole('button', { name: /upload selected \(1\)/i }));
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      captured!({
        event_type: 'summary',
        documents_created: { new: 1, new_version: 0 },
        metadata_pending: 0,
        edges_created: {},
        edges_staged: {},
        edges_removed: 0,
        edges_dropped: 2,
        abstracts_generated: 1,
        abstracts_deferred: 0,
        error_count: 0,
        errors: [],
        edge_warnings: [
          {
            source: 'doc_v2',
            target: 'doc_v1',
            edge_type: 'supersedes',
            reason: 'supersede_target_not_transitionable',
            detail: "observed state 'completed' does not permit supersede",
          },
          {
            source: 'imports/new.md',
            target: 'imports/old.md',
            edge_type: 'supersedes',
            reason: 'ingestion_failed',
            detail: 'Target file failed ingestion: imports/old.md',
          },
        ],
      });
    });

    expect(screen.getByText(/\(2 dropped\)/)).toBeInTheDocument();
    expect(screen.getByText(/Edge warnings \(2\)/)).toBeInTheDocument();
    expect(screen.getByText(/supersede_target_not_transitionable/)).toBeInTheDocument();
    expect(screen.getByText(/doc_v2/)).toBeInTheDocument();
    expect(screen.getByText(/doc_v1/)).toBeInTheDocument();
    expect(screen.getByText(/ingestion_failed/)).toBeInTheDocument();
    expect(screen.getByText(/does not permit supersede/)).toBeInTheDocument();
  });

  it('E7: a summary without edge warnings renders no warnings block', async () => {
    const user = userEvent.setup();
    let captured: ((e: BatchIngestEvent) => void) | null = null;
    uploadBatchIngestMock.mockImplementation((_vaultId, _items, onEvent) => {
      captured = onEvent;
      return new Promise<void>(() => {});
    });

    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    const input = await screen.findByTestId('upload-file-input');
    await user.upload(input, [new File(['one'], 'one.md', { type: 'text/markdown' })]);
    await user.click(await screen.findByRole('button', { name: /upload selected \(1\)/i }));
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      captured!({
        event_type: 'summary',
        documents_created: { new: 1, new_version: 0 },
        metadata_pending: 0,
        edges_created: {},
        edges_staged: {},
        edges_removed: 0,
        edges_dropped: 0,
        abstracts_generated: 1,
        abstracts_deferred: 0,
        error_count: 0,
        errors: [],
      });
    });

    expect(screen.getByText('Results Summary')).toBeInTheDocument();
    expect(screen.queryByText(/Edge warnings/)).not.toBeInTheDocument();
  });

  const LIMIT = 500 * 1024 * 1024;

  // A file that reports `bytes` as its size without holding them.
  function sized(name: string, bytes: number): File {
    const file = new File(['x'], name);
    Object.defineProperty(file, 'size', { value: bytes });
    return file;
  }

  it('E16: a selection over the limit is refused in plain words before anything is sent', async () => {
    const user = userEvent.setup();
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    await user.upload(
      await screen.findByTestId('upload-file-input'),
      [sized('big.md', LIMIT + 1)],
    );
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'These files are 501 MB together. One upload can hold 500 MB.',
    );
    const button = screen.getByRole('button', { name: /Upload Selected/ });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(uploadBatchIngestMock).not.toHaveBeenCalled();
  });

  it('E17: files are counted together, and only the selected ones', async () => {
    const user = userEvent.setup();
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    await user.upload(
      await screen.findByTestId('upload-file-input'),
      [0, 1, 2, 3, 4, 5].map(n => sized(`f${n}.md`, LIMIT / 5)),
    );
    expect(await screen.findByRole('alert')).toHaveTextContent('600 MB together');
    // Taking one file out brings the selection to the limit exactly.
    await user.click(within(screen.getByRole('row', { name: /f0\.md/ })).getByRole('checkbox'));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Upload Selected/ })).toBeEnabled();
  });

  it.each([
    [200 * 1024 * 1024, '200 MB'],
    [524288, '512 KB'],
    [1572864, '1,536 KB'],
    [1025, '1,025 bytes'],
  ] as const)('E18: a server refusal gives the limit of %i bytes in plain words', async (limit, label) => {
    const user = userEvent.setup();
    uploadBatchIngestMock.mockRejectedValue(
      new ApiError('batch_upload_too_large', 'The upload is over the limit of 209715200 bytes.', {
        max_bytes: limit,
      }),
    );
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    await user.upload(await screen.findByTestId('upload-file-input'), [new File(['x'], 'a.md')]);
    await user.click(await screen.findByRole('button', { name: /Upload Selected/ }));
    expect(await screen.findByText('Ingestion refused')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(
      `The upload is too large. One upload can hold ${label}.`,
    );
    expect(screen.getByRole('alert')).not.toHaveTextContent('209715200');
  });

  it('E19: an upload ended because it paused says so, and that it can be sent again', async () => {
    const user = userEvent.setup();
    uploadBatchIngestMock.mockRejectedValue(
      new ApiError('request_body_timeout', 'No part of the request body arrived for 30 seconds.', null),
    );
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    await user.upload(await screen.findByTestId('upload-file-input'), [new File(['x'], 'a.md')]);
    await user.click(await screen.findByRole('button', { name: /Upload Selected/ }));
    expect(await screen.findByText('Ingestion refused')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(
      'The upload paused for 30 seconds, so it was ended and nothing was added. You can send the files again.',
    );
    // It is sent again only when the user asks.
    expect(uploadBatchIngestMock).toHaveBeenCalledTimes(1);
  });

  it('E5: an unsupported file is flagged and excluded from the upload payload', async () => {
    const user = userEvent.setup();
    uploadBatchIngestMock.mockResolvedValue();

    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    const input = await screen.findByTestId('upload-file-input');
    await user.upload(input, [
      new File(['ok'], 'good.md', { type: 'text/markdown' }),
      new File(['no'], 'notes.txt', { type: 'text/plain' }),
    ]);

    // Step 2 preview: the .txt is marked Unsupported; only one file is selectable.
    expect(await screen.findByText('Unsupported')).toBeInTheDocument();
    const uploadBtn = await screen.findByRole('button', { name: /upload selected \(1\)/i });
    await user.click(uploadBtn);

    expect(uploadBatchIngestMock).toHaveBeenCalledTimes(1);
    const items = uploadBatchIngestMock.mock.calls[0][1];
    expect(items).toHaveLength(1);
    expect(items[0].file.name).toBe('good.md');
    expect(items[0].source_type).toBe('markdown');
  });
});

describe('Ingest view — how a run ended', () => {
  const names = ['one.md', 'two.md', 'three.md'];

  async function upload(run: (onEvent: (e: BatchIngestEvent) => void, signal: AbortSignal) => Promise<void>) {
    detectIngestProfileMock.mockResolvedValue('hosted');
    uploadBatchIngestMock.mockImplementation((_vault, _items, onEvent, signal) => run(onEvent, signal!));
    const user = userEvent.setup();
    render(<TestWrapper vaultId="example_vault" vault={mockVault} />);
    await user.upload(
      await screen.findByTestId('upload-file-input'),
      names.map(n => new File([n], n, { type: 'text/markdown' })),
    );
    await user.click(await screen.findByRole('button', { name: /upload selected \(3\)/i }));
    return user;
  }

  const done = (file_index: number): BatchIngestEvent => ({
    event_type: 'progress', file_index, total_files: 3, filename: names[file_index],
    stage: 'projection', status: 'completed', document_id: `aaaaaaaa_${file_index}`,
  });

  const unknown = () =>
    Array.from(screen.getByTestId('unknown-outcomes').querySelectorAll('li')).map(li => li.textContent);

  it('E10: a stream cut in the first file is interrupted, and names every file', async () => {
    await upload(() => Promise.reject(new TypeError('network error')));
    expect(await screen.findByText('Ingestion interrupted')).toBeInTheDocument();
    expect(screen.queryByText('Ingestion complete')).not.toBeInTheDocument();
    expect(unknown()).toEqual(names);
    expect(screen.getByRole('alert')).toHaveTextContent('network error');
    expect(screen.getByRole('alert')).toHaveTextContent('If the server had begun a file');
  });

  it('E11: a stream that ends without a summary is interrupted', async () => {
    await upload(async onEvent => { onEvent(done(0)); });
    expect(await screen.findByText('Ingestion interrupted')).toBeInTheDocument();
    expect(unknown()).toEqual(['two.md', 'three.md']);
    expect(screen.getByTestId('error-count')).toHaveTextContent('Not known');
    expect(screen.queryByText('Results Summary')).not.toBeInTheDocument();
  });

  it('E11a: a failure received before the cut is at least one error', async () => {
    await upload(async onEvent => {
      onEvent({
        event_type: 'progress', file_index: 0, total_files: 3, filename: 'one.md',
        stage: 'projection', status: 'failed', error: 'refused',
      });
    });
    expect(await screen.findByText('Ingestion interrupted')).toBeInTheDocument();
    expect(screen.getByTestId('error-count')).toHaveTextContent('At least 1');
  });

  it('E12: Cancel is reported as cancelled', async () => {
    const user = await upload((onEvent, signal) => new Promise((_, reject) => {
      onEvent(done(0));
      signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
    }));
    await user.click(await screen.findByRole('button', { name: 'Cancel' }));
    expect(await screen.findByText('Ingestion cancelled')).toBeInTheDocument();
    expect(unknown()).toEqual(['two.md', 'three.md']);
  });

  it('E13: a summary completes the run and names files whose processing failed', async () => {
    await upload(async onEvent => {
      [0, 1, 2].forEach(i => onEvent(done(i)));
      onEvent({
        event_type: 'summary', documents_created: { new: 3, new_version: 0 }, metadata_pending: 0,
        edges_created: {}, edges_staged: {}, edges_removed: 0, edges_dropped: 0,
        abstracts_generated: 2, abstracts_deferred: 0, error_count: 0, errors: [], dry_run: false,
        pipeline_failures: [{ file_index: 1, filename: 'two.md', document_id: 'aaaaaaaa_1', pipeline_error: 'index refused' }],
      });
    });
    expect(await screen.findByText('Ingestion complete')).toBeInTheDocument();
    expect(screen.getByTestId('error-count')).toHaveTextContent('0');
    expect(screen.queryByTestId('unknown-outcomes')).not.toBeInTheDocument();
    expect(screen.getByTestId('pipeline-failures')).toHaveTextContent('two.md: index refused');
  });

  it('E14: a request refused before the stream is refused, and names no file', async () => {
    await upload(() => Promise.reject(new ApiError('vault_migration_in_flight', 'A migration is running.')));
    expect(await screen.findByText('Ingestion refused')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('A migration is running.');
    expect(screen.getByRole('alert')).toHaveTextContent('No file was started.');
    expect(screen.queryByText(/Send the files again/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('unknown-outcomes')).not.toBeInTheDocument();
    names.forEach(name => expect(screen.queryByText(name)).not.toBeInTheDocument());
    expect(screen.getByTestId('ingest-progress-bar')).not.toHaveStyle({ background: '#2e7d32' });
  });

  it.each(['NO_BODY', 'sage_upstream_timeout', 'sage_upstream_unavailable', 'HTTP_504'])(
    'E15: %s does not show whether the run began, so it is interrupted',
    async code => {
      await upload(() => Promise.reject(new ApiError(code, 'no answer')));
      expect(await screen.findByText('Ingestion interrupted')).toBeInTheDocument();
      expect(unknown()).toEqual(names);
    },
  );
});
