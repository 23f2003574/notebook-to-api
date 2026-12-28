// The steps of the dashboard tour, in order. `target` is the data-tour value of the part of the page a step points at; a
// step without one, or whose part is not on the page, is shown in the middle of the screen.
export const TOUR_STEPS = [
  {
    title: 'Welcome to notebook-to-api',
    text: 'It turns the functions in a Jupyter notebook into a web API. There are three steps: upload, compile and try it. This tour takes under a minute.',
  },
  {
    target: 'upload',
    title: '1. Upload a notebook',
    text: 'Drop an .ipynb file here, or a .zip if the notebook needs data files. Each function in the notebook becomes one endpoint.',
  },
  {
    target: 'compile',
    title: '2. Compile it',
    text: 'Press Compile Now to build the API. The defaults suit most notebooks. Tick network access only if yours has to call the internet.',
  },
  {
    target: 'logs',
    title: 'See what happened',
    text: 'Progress and errors show up here. If a compile fails, look here first.',
  },
  {
    target: 'results',
    title: '3. Try your endpoints',
    text: 'After you upload a notebook, its endpoints appear in this column with a form for calling them. First start the app in a terminal: python -m backend.cli serve, then the path of your notebook.',
  },
  {
    target: 'library',
    title: 'Your notebooks',
    text: 'Every notebook you upload is kept here. You can open it again, go back to an earlier version or delete it. Deleted notebooks go to the trash first.',
  },
  {
    target: 'files',
    title: 'Put it online',
    text: 'Preview the Dockerfile and the other files you need to run your API on a server.',
  },
  {
    target: 'tour-button',
    title: 'You are ready',
    text: 'Start by uploading a notebook. This button opens the tour again whenever you want it.',
  },
]
