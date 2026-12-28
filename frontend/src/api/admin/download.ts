/** Admin file downloads through the shared client. */

import { isAxiosError } from 'axios'
import type { AxiosResponse } from 'axios'
import apiClient from '@/api/client'

/**
 * Download a file. A failed request answers with a blob too, so its JSON body is parsed
 * to keep the API's reason readable for getApiErrorMessage.
 */
export async function downloadBlob(url: string): Promise<AxiosResponse<Blob>> {
  try {
    return await apiClient.get<Blob>(url, { responseType: 'blob' })
  } catch (error) {
    if (isAxiosError(error) && error.response?.data instanceof Blob) {
      const response = error.response
      const body = await (response.data as Blob).text()
      try {
        response.data = JSON.parse(body)
      } catch {
        // Not JSON, for example a proxy's error page: the status text has to do
      }
    }
    throw error
  }
}
