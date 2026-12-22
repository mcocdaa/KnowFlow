import { describe, it, expect, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { PluginRenderer, initializePlugins } from '../../src/plugins';
import { renderWithProviders } from '../utils/renderWithProviders';
import type { KeyDefinition } from '../../src/types';

initializePlugins();

const baseKey = (name: string): KeyDefinition => ({
  name,
  title: name,
  value_type: name === 'rag_domains' ? 'array' : 'string',
  default_value: name === 'rag_domains' ? '[]' : 'inherit',
  description: '',
  category_name: 'basic_category',
  is_required: false,
  is_visible: true,
  plugin_name: 'rag_retrieval',
  delete_with_plugin: false,
  is_public: true,
  is_private: false,
  created_at: '2026-12-22',
  updated_at: '2026-12-22',
});

describe('rag_retrieval plugin renderer', () => {
  it('renders visibility tags for public and private states', () => {
    renderWithProviders(
      <>
        <PluginRenderer
          pluginName="rag_retrieval"
          value="public"
          itemId="1"
          keyDefinition={baseKey('rag_visibility')}
          onUpdate={vi.fn()}
          readOnly
        />
        <PluginRenderer
          pluginName="rag_retrieval"
          value="private"
          itemId="2"
          keyDefinition={baseKey('rag_visibility')}
          onUpdate={vi.fn()}
          readOnly
        />
      </>,
    );
    expect(screen.getByText('公开检索')).toBeInTheDocument();
    expect(screen.getByText('禁止外检')).toBeInTheDocument();
  });

  it('renders rag_domains tags', () => {
    renderWithProviders(
      <PluginRenderer
        pluginName="rag_retrieval"
        value={['backend', 'docs']}
        itemId="1"
        keyDefinition={baseKey('rag_domains')}
        onUpdate={vi.fn()}
        readOnly
      />,
    );
    expect(screen.getByText('backend')).toBeInTheDocument();
    expect(screen.getByText('docs')).toBeInTheDocument();
  });
});
