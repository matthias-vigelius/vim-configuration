local set = vim.opt

set.smartindent=true
set.tabstop=3
set.shiftwidth=3
set.expandtab=true
set.makeprg="cmake --build ../build_clang/Debug --target all"

set.splitbelow = true

set.ignorecase = true
set.smartcase = true
set.gdefault = true

vim.keymap.set('n', '<space>wo', "<C-W>o")
vim.keymap.set('n', '<space>wh', "<C-W>h")
vim.keymap.set('n', '<space>wj', "<C-W>j")
vim.keymap.set('n', '<space>wk', "<C-W>k")
vim.keymap.set('n', '<space>wl', "<C-W>l")

vim.pack.add({
   {src = 'https://github.com/neovim/nvim-lspconfig'},
   {src = 'https://github.com/adam-wolski/nvim-lsp-clangd-highlight'},
   {src = 'https://github.com/jacoborus/tender.vim'},
   {src = 'https://github.com/nvim-treesitter/nvim-treesitter'},
})

-- language server
-- Mappings.
-- See `:help vim.diagnostic.*` for documentation on any of the below functions
local opts = { noremap=true, silent=true }
vim.keymap.set('n', '<space>e', vim.diagnostic.open_float, opts)
vim.keymap.set('n', '[d', vim.diagnostic.goto_prev, opts)
vim.keymap.set('n', ']d', vim.diagnostic.goto_next, opts)
vim.keymap.set('n', '<space>q', vim.diagnostic.setloclist, opts)

-- Use an on_attach function to only map the following keys
-- after the language server attaches to the current buffer
local on_attach = function(client, bufnr)
  -- Enable completion triggered by <c-x><c-o>
  vim.api.nvim_buf_set_option(bufnr, 'omnifunc', 'v:lua.vim.lsp.omnifunc')

  -- Mappings.
  -- See `:help vim.lsp.*` for documentation on any of the below functions
  local bufopts = { noremap=true, silent=true, buffer=bufnr }
  vim.keymap.set('n', 'gD', vim.lsp.buf.declaration, bufopts)
  vim.keymap.set('n', 'gd', vim.lsp.buf.definition, bufopts)
  vim.keymap.set('n', 'K', vim.lsp.buf.hover, bufopts)
  vim.keymap.set('n', 'gi', vim.lsp.buf.implementation, bufopts)
  vim.keymap.set('n', '<C-k>', vim.lsp.buf.signature_help, bufopts)
  vim.keymap.set('n', '<space>wa', vim.lsp.buf.add_workspace_folder, bufopts)
  vim.keymap.set('n', '<space>wr', vim.lsp.buf.remove_workspace_folder, bufopts)
--  vim.keymap.set('n', '<space>wl', function()
--    print(vim.inspect(vim.lsp.buf.list_workspace_folders()))
--  end, bufopts)
  vim.keymap.set('n', '<space>D', vim.lsp.buf.type_definition, bufopts)
  vim.keymap.set('n', '<space>rn', vim.lsp.buf.rename, bufopts)
  vim.keymap.set('n', '<space>ca', vim.lsp.buf.code_action, bufopts)
  vim.keymap.set('n', 'gr', vim.lsp.buf.references, bufopts)
  vim.keymap.set('n', '<space>f', function() vim.lsp.buf.format { async = true } end, bufopts)
  vim.keymap.set('v', '<space>f', function() vim.lsp.buf.format { async = true } end, bufopts)

  vim.keymap.set('n', '<space>s', vim.lsp.buf.document_symbol, bufopts)
  vim.keymap.set('n', '<space>o', vim.lsp.buf.workspace_symbol, bufopts)

  -- syntax highlighting
  -- vim.lsp.semantic_tokens.start(client, bufnr)
end

local lsp_flags = {
  -- This is the default in Nvim 0.7+
  debounce_text_changes = 150,
}

vim.lsp.enable('clangd')
vim.lsp.enable('ty')

vim.lsp.config('clangd',
{
    on_attach = on_attach,
    flags = lsp_flags,
    cmd = {'clangd-19'}
})

local nmap = function(key, effect)
  vim.keymap.set('n', key, effect, { silent = true, noremap = true })
end

vim.cmd(":colorscheme tender")

-- since 0.13 the legacy zip plugin (which can write back into archives) is an optional package
vim.cmd.packadd('old-zip')
vim.cmd("au BufReadCmd *.parx call zip#Browse(expand(\"<amatch>\"))")

-- show whitespaces
-- note that <CR> are never shown unless we open the file in 
-- binary mode '-b'
-- However, it can be seen from the fileformat (DOS)
vim.cmd("set list lcs=tab:!·,trail:·")

-- Properly use treesitter with git difftool
-- https://www.phind.com/search/cmcw0yadp0000206k23v05nbn
-- Add to init.lua
local M = {}

M.git_diff_config = function()
    local bufnr = vim.api.nvim_get_current_buf()
    local ft = vim.bo[bufnr].filetype
    
    if ft == "diff" then
        require('nvim-treesitter.configs').disable(bufnr)
    end
end

vim.api.nvim_create_autocmd('FileType', {
    pattern = 'diff',
    callback = M.git_diff_config,
})
