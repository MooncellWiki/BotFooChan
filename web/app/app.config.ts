export default defineAppConfig({
  ui: {
    colors: {
      primary: 'sky',
      neutral: 'zinc',
    },
    card: {
      slots: {
        root: 'min-w-0',
        header: 'p-4 sm:px-5',
        body: 'p-4 sm:p-5',
        footer: 'p-4 sm:px-5',
      },
    },
    table: {
      slots: {
        root: 'max-w-full',
        th: 'whitespace-nowrap text-xs font-medium text-muted',
        td: 'py-3',
      },
    },
    formField: {
      slots: {
        root: 'min-w-0',
        labelWrapper: 'flex-wrap',
        label: '[overflow-wrap:anywhere]',
        description: '[overflow-wrap:anywhere]',
      },
    },
  },
})
