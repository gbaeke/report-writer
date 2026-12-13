import '@/index.css'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter, Route, Routes } from 'react-router'
import { Toaster } from 'sonner'
import { Shell } from '@/components/Shell'
import { setupApiClient } from '@/lib/api'
import { ThemeProvider } from '@/lib/theme'
import { DefinitionForm } from '@/pages/DefinitionForm'
import { Definitions } from '@/pages/Definitions'
import { NotFound } from '@/pages/NotFound'
import { RunPage } from '@/pages/RunPage'
import { Runs } from '@/pages/Runs'

setupApiClient()
const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: 10_000 } } })

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <Routes>
            <Route element={<Shell />}>
              <Route index element={<Runs />} />
              <Route path="runs/:id" element={<RunPage />} />
              <Route path="definitions" element={<Definitions />} />
              <Route path="definitions/new" element={<DefinitionForm />} />
              <Route path="definitions/:id" element={<DefinitionForm />} />
              <Route path="*" element={<NotFound />} />
            </Route>
          </Routes>
        </BrowserRouter>
        <Toaster richColors />
      </QueryClientProvider>
    </ThemeProvider>
  </StrictMode>,
)
